# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import datetime
import uuid

import psycopg
from restalchemy.common import contexts

from workspace.services.messenger_workers import agents, retention


def _maintenance(monkeypatch):
    worker = agents.MessengerWorkerAgent()
    monkeypatch.setattr(worker, "_summarize_one_topic", lambda: None)
    worker._iteration()


def test_worker_retires_completed_outbox_without_deleting_messages(
    api, db, monkeypatch
):
    stream = api.post(
        "/v1/messenger/streams/", json={"name": "Retained messages"}
    ).json()
    message = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "topic_uuid": stream["default_topic_uuid"],
            "payload": {"kind": "markdown", "content": "Keep this message"},
        },
    ).json()
    db.execute(
        "UPDATE messenger_projection_tasks SET status='completed',updated_at=now()-interval '2 hours'"
    )
    db.execute(
        "UPDATE messenger_domain_outbox_events SET created_at=now()-interval '2 hours'"
    )
    assert (
        db.execute("SELECT count(*) FROM messenger_domain_outbox_events").fetchone()[0]
        > 0
    )
    _maintenance(monkeypatch)
    assert db.execute(
        "SELECT count(*) FROM messenger_domain_outbox_events"
    ).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM messenger_projection_tasks").fetchone() == (
        0,
    )
    assert (
        api.get("/v1/messenger/messages/" + message["uuid"]).json()["payload"]
        == message["payload"]
    )


def _outbox(db, status="completed", age_hours=2, project=None):
    project = project or uuid.uuid4()
    identifier = uuid.uuid4()
    db.execute(
        "INSERT INTO messenger_domain_outbox_events(uuid,project_id,event_kind,scope_kind,scope_key,payload,created_at) "
        "VALUES (%s,%s,'content_mentions','message',%s,'{}',now()-interval '3 hours')",
        (identifier, project, str(identifier)),
    )
    db.execute(
        "UPDATE messenger_projection_tasks SET status=%s,updated_at=now()-%s*interval '1 hour' WHERE outbox_event_uuid=%s",
        (status, age_hours, identifier),
    )
    return identifier


def _prune(category, **options):
    with contexts.Context().session_manager() as session:
        return retention.prune(
            session, category, datetime.datetime.now(datetime.timezone.utc), **options
        )


def test_collection_is_bounded_and_preserves_pending_errors_and_recent_completions(db):
    old = [_outbox(db), _outbox(db)]
    keep = [
        _outbox(db, "pending"),
        _outbox(db, "failed"),
        _outbox(db, "dead_letter"),
        _outbox(db, age_hours=0),
    ]
    assert _prune("outbox", batch_size=1) == 1
    assert db.execute(
        "SELECT count(*) FROM messenger_domain_outbox_events WHERE uuid=ANY(%s)", (old,)
    ).fetchone() == (1,)
    assert _prune("outbox", batch_size=1) == 1
    assert _prune("outbox", batch_size=1) == 0
    assert {
        row[0] for row in db.execute("SELECT uuid FROM messenger_domain_outbox_events")
    } == set(keep)


def test_configurable_retention_and_locked_outbox_roots(db, _test_database_url):
    old = _outbox(db, age_hours=1.5)
    assert _prune("outbox", retention_seconds=7200) == 0
    with psycopg.connect(_test_database_url) as other:
        other.execute(
            "SELECT 1 FROM messenger_domain_outbox_events WHERE uuid=%s FOR UPDATE",
            (old,),
        )
        assert _prune("outbox") == 0
    assert _prune("outbox") == 1


def test_fanout_descendants_finish_before_root_collection(api, db):
    stream = api.post("/v1/messenger/streams/", json={"name": "Fanout"}).json()
    message = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "topic_uuid": stream["default_topic_uuid"],
            "payload": {"kind": "markdown", "content": "Keep"},
        },
    ).json()
    event = _outbox(db, project=uuid.UUID(api.project_id))
    root = uuid.uuid4()
    db.execute(
        "INSERT INTO messenger_fanout_roots(uuid,project_id,outbox_event_uuid,placement_uuid,status,created_at,updated_at) VALUES (%s,%s,%s,%s,'pending',now()-interval '2 hours',now()-interval '2 hours')",
        (root, api.project_id, event, message["uuid"]),
    )
    _prune("outbox")
    assert db.execute(
        "SELECT 1 FROM messenger_domain_outbox_events WHERE uuid=%s", (event,)
    ).fetchone() == (1,)
    db.execute(
        "UPDATE messenger_fanout_roots SET status='completed' WHERE uuid=%s", (root,)
    )
    _prune("outbox")
    assert (
        db.execute(
            "SELECT 1 FROM messenger_fanout_roots WHERE uuid=%s", (root,)
        ).fetchone()
        is None
    )


def _page(db, text, old=True):
    return db.execute(
        "INSERT INTO messenger_message_contents(workspace_content,created_at) VALUES (jsonb_build_object('kind','markdown','content',%s::text),now()-%s*interval '1 hour') RETURNING uuid",
        (text, 2 if old else 0),
    ).fetchone()[0]


def test_unused_contents_collection_preserves_every_edit_revision(api, db):
    stream = api.post("/v1/messenger/streams/", json={"name": "Revisions"}).json()
    message = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "topic_uuid": stream["default_topic_uuid"],
            "payload": {"kind": "markdown", "content": "Initial"},
        },
    ).json()
    previous = _page(db, "Old referenced version")
    canonical = db.execute(
        "SELECT message_uuid FROM messenger_message_placements WHERE uuid=%s",
        (message["uuid"],),
    ).fetchone()[0]
    db.execute(
        "UPDATE messenger_messages SET content_uuid=%s WHERE uuid=%s",
        (previous, canonical),
    )
    assert (
        api.put(
            "/v1/messenger/messages/" + message["uuid"],
            json={"payload": {"kind": "markdown", "content": "Current"}},
        ).status_code
        == 200
    )
    orphan = _page(db, "Unreferenced page")
    fresh = _page(db, "New unreferenced page", old=False)
    assert _prune("contents") == 1
    assert (
        db.execute(
            "SELECT 1 FROM messenger_message_contents WHERE uuid=%s", (orphan,)
        ).fetchone()
        is None
    )
    assert db.execute(
        "SELECT count(*) FROM messenger_message_contents WHERE uuid=ANY(%s)",
        ([previous, fresh],),
    ).fetchone() == (2,)
    assert (
        api.get("/v1/messenger/messages/" + message["uuid"]).json()["payload"][
            "content"
        ]
        == "Current"
    )


def test_content_fk_pins_make_collection_skip_an_inflight_consumer(
    db, _test_database_url
):
    content = _page(db, "Pinned by a consumer")
    with psycopg.connect(_test_database_url) as consumer:
        consumer.execute(
            "SELECT 1 FROM messenger_message_contents WHERE uuid=%s FOR KEY SHARE",
            (content,),
        )
        _prune("contents")
        assert db.execute(
            "SELECT 1 FROM messenger_message_contents WHERE uuid=%s", (content,)
        ).fetchone() == (1,)
    _prune("contents")
    assert (
        db.execute(
            "SELECT 1 FROM messenger_message_contents WHERE uuid=%s", (content,)
        ).fetchone()
        is None
    )
