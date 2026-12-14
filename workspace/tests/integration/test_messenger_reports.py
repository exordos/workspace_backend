# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0.

import concurrent.futures
import datetime
import threading
import uuid

import psycopg
import pytest

from workspace.common import mutation_journal_opts
from workspace.messenger_api.dm import reports
from workspace.tests.integration import conftest
from workspace.tests.integration import test_messenger_v2 as native
from workspace.tests.integration import test_mutation_journal as journal


def report_path(collection, target):
    return f"{collection}{target}/actions/report/invoke"


conversation = journal.conversation


def test_report_receipts_and_visibility(api, db, conversation):
    stream, messages, peer = conversation
    outsider = uuid.uuid4()
    other_project = uuid.uuid4()
    native._register_project_user(db, other_project, peer)
    assert api.get(native.STREAMS, user=outsider).status_code == 200

    def side_effects():
        return db.execute(
            """SELECT
                (SELECT count(*) FROM messenger_mutation_commands WHERE project_id=%s),
                (SELECT count(*) FROM messenger_domain_outbox_events WHERE project_id=%s),
                (SELECT count(*) FROM messenger_publication_outbox WHERE project_id=%s),
                (SELECT count(*) FROM m_workspace_visible_events WHERE project_id=%s)""",
            (api.project_id,) * 4,
        ).fetchone()

    before = side_effects()
    for collection, target_type, target in (
        (native.MESSAGES, "message", messages[0]["uuid"]),
        (native.STREAMS, "stream", stream["uuid"]),
        (native.STREAM_TOPICS, "topic", stream["default_topic_uuid"]),
    ):
        path = report_path(collection, target)
        body = {
            "report_uuid": str(uuid.uuid4()),
            "reason": "spam",
            "comment": "🎵" * 2000,
        }
        for options in ({"user": outsider}, {"user": peer, "project": other_project}):
            assert api.post(path, json=body, **options).status_code == 404
        assert (
            api.post(report_path(collection, uuid.uuid4()), json=body).status_code
            == 404
        )
        created = api.post(path, json=body, user=peer)
        assert created.status_code == 200, created.text
        replay = api.post(path, json=body, user=peer)
        assert replay.status_code == 200
        assert replay.json() == created.json()
        rows = db.execute(
            """SELECT project_id, user_uuid, target_type, target_uuid, reason, comment, created_at
               FROM messenger_reports WHERE report_uuid=%s""",
            (body["report_uuid"],),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][:-1] == (
            uuid.UUID(api.project_id),
            peer,
            target_type,
            uuid.UUID(target),
            "spam",
            body["comment"],
        )
        receipt = created.json()
        assert set(receipt) == {"report_uuid", "created_at"}
        assert receipt["report_uuid"] == body["report_uuid"]
        assert (
            datetime.datetime.fromisoformat(
                receipt["created_at"].replace("Z", "+00:00")
            )
            == rows[0][-1]
        )
    assert side_effects() == before


def test_report_conflict_preserves_first_submission_and_scopes_key(
    api, db, conversation
):
    stream, messages, peer = conversation
    path = report_path(native.MESSAGES, messages[0]["uuid"])
    body = {"report_uuid": str(uuid.uuid4()), "reason": "fraud"}
    first = api.post(path, json=body)
    assert first.status_code == 200, first.text
    for other_path, other_body in (
        (path, dict(body, reason="other")),
        (path, dict(body, comment="New details")),
        (report_path(native.MESSAGES, messages[1]["uuid"]), body),
        (report_path(native.STREAMS, stream["uuid"]), body),
    ):
        assert api.post(other_path, json=other_body).status_code == 409
    assert api.post(path, json=body).json() == first.json()
    assert api.post(path, json=dict(body, reason="other"), user=peer).status_code == 200
    project = uuid.uuid4()
    other = api.post(native.STREAMS, project=project, json={"name": "Other project"})
    assert other.status_code == 201, other.text
    other_path = report_path(native.STREAMS, other.json()["uuid"])
    assert api.post(other_path, project=project, json=body).status_code == 200
    rows = db.execute(
        "SELECT reason, comment FROM messenger_reports WHERE report_uuid=%s ORDER BY reason",
        (body["report_uuid"],),
    ).fetchall()
    assert rows == [("fraud", None), ("fraud", None), ("other", None)]


@pytest.mark.parametrize("collection", [native.STREAMS, native.STREAM_TOPICS])
def test_report_key_cannot_be_reused_for_recreated_target(api, collection):
    target = str(uuid.uuid4())
    values = {"uuid": target, "name": "Original"}
    if collection == native.STREAM_TOPICS:
        stream = api.post(native.STREAMS, json={"name": "Parent"})
        assert stream.status_code == 201, stream.text
        values["stream_uuid"] = stream.json()["uuid"]
    original = api.post(collection, json=values)
    assert original.status_code == 201, original.text
    assert original.json()["uuid"] == target
    path = report_path(collection, target)
    body = {"report_uuid": str(uuid.uuid4()), "reason": "spam"}
    first = api.post(path, json=body)
    assert first.status_code == 200, first.text

    renamed = api.put(collection + target, json={"name": "Renamed"})
    assert renamed.status_code == 200, renamed.text
    assert api.post(path, json=body).json() == first.json()
    assert api.delete(collection + target).status_code == 204
    assert api.post(path, json=body).status_code == 404

    replacement = api.post(collection, json=values)
    assert replacement.status_code == 201, replacement.text
    assert replacement.json()["uuid"] == target
    assert api.post(path, json=body).status_code == 409
    fresh = dict(body, report_uuid=str(uuid.uuid4()))
    assert api.post(path, json=fresh).status_code == 200


def test_report_rejects_invalid_input_without_writing(api, db, conversation):
    stream, _, _ = conversation
    path = report_path(native.STREAMS, stream["uuid"])
    body = {"report_uuid": str(uuid.uuid4()), "reason": "spam"}
    for invalid in (
        [],
        {},
        {"reason": "spam"},
        {"report_uuid": body["report_uuid"]},
        dict(body, report_uuid=42),
        dict(body, report_uuid="invalid"),
        dict(body, reason="unknown"),
        dict(body, reason=None),
        dict(body, comment=False),
        dict(body, comment=None),
        dict(body, comment="ab\x00cd"),
        dict(body, comment="x" * 2001),
        dict(body, user_uuid=str(uuid.uuid4())),
        dict(body, project_id=api.project_id),
        dict(body, target_uuid=stream["uuid"]),
        dict(body, source={"kind": "native"}),
        dict(body, resource={}),
        dict(body, fn="unexpected"),
    ):
        response = api.post(path, json=invalid)
        assert response.status_code == 400, response.text
    assert api.post(path, params=body).status_code == 400
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_reports WHERE project_id=%s",
            (api.project_id,),
        ).fetchone()[0]
        == 0
    )


def test_concurrent_retries_return_one_receipt(api, db, conversation):
    stream, _, _ = conversation
    report_uuid = uuid.uuid4()
    ready = threading.Barrier(2)

    def submit():
        with psycopg.connect(
            conftest.TEST_DB_URL, row_factory=psycopg.rows.dict_row
        ) as session:
            ready.wait(timeout=5)
            return reports.record(
                session,
                uuid.UUID(api.project_id),
                uuid.UUID(api.user_uuid),
                "stream",
                stream,
                {"report_uuid": report_uuid, "reason": "harassment"},
            )

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        submissions = [pool.submit(submit) for _ in range(2)]
        first, second = [job.result(timeout=10) for job in submissions]
    assert first == second
    assert db.execute(
        "SELECT report_uuid, created_at FROM messenger_reports WHERE report_uuid=%s",
        (report_uuid,),
    ).fetchall() == [(report_uuid, first["created_at"])]


def test_deleted_message_keeps_report_but_cannot_be_reported_again(
    api, db, conversation, monkeypatch
):
    monkeypatch.setattr(mutation_journal_opts, "enabled", lambda: False)
    _, messages, peer = conversation
    target = messages[0]["uuid"]
    path = report_path(native.MESSAGES, target)
    body = {"report_uuid": str(uuid.uuid4()), "reason": "inappropriate_content"}
    assert api.post(path, json=body, user=peer).status_code == 200
    assert api.delete(native.MESSAGES + target).status_code == 204
    assert api.post(path, json=body, user=peer).status_code == 404
    assert db.execute(
        "SELECT target_uuid FROM messenger_reports WHERE report_uuid=%s",
        (body["report_uuid"],),
    ).fetchall() == [(uuid.UUID(target),)]
