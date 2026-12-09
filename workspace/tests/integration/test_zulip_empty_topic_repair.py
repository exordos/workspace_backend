# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import asyncio
import unittest.mock
import uuid

from workspace.bridges.zulip import empty_topics
from workspace.services import zulip_outgoing
from workspace.tests.integration import test_zulip_incoming as incoming_tests


incoming = incoming_tests.incoming


def test_repair_moves_verified_placements_and_preserves_flags_and_drafts(
    incoming, monkeypatch
):
    api, db, account, _, database_url = incoming
    project_id = account["project_id"]
    events = []
    for identifier, subject in (
        (101, ""),
        (102, "general chat"),
        (103, "general chat"),
        (104, "General"),
    ):
        event = incoming_tests.event(f"Message {identifier}", identifier)
        event["message"]["subject"] = subject
        events.append(event)
    incoming_tests.apply(incoming, *events)

    def messages():
        return {
            row["provider_identity"]: row
            for row in api.get("/v1/messenger/messages/").json()
        }

    initial = messages()
    stream_uuid = initial["101"]["stream_uuid"]
    canonical = initial["101"]["topic_uuid"]
    alias = initial["102"]["topic_uuid"]
    assert alias != canonical
    assert initial["103"]["topic_uuid"] == alias
    assert initial["104"]["topic_uuid"] not in (alias, canonical)

    for table in ("unreads", "stars"):
        db.execute(
            f"INSERT INTO messenger_user_message_{table} "
            "(project_id,user_uuid,placement_uuid,stream_uuid,topic_uuid) "
            "VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (project_id, api.user_uuid, initial["102"]["uuid"], stream_uuid, alias),
        )
    initial = messages()
    assert not initial["102"]["read"] and initial["102"]["starred"]
    draft = api.post(
        "/v1/messenger/drafts/",
        json={
            "uuid": str(uuid.uuid4()),
            "stream_uuid": stream_uuid,
            "topic_uuid": alias,
            "payload": {"kind": "markdown", "content": "Keep this draft"},
        },
    )
    assert draft.status_code == 201
    draft_id = draft.json()["uuid"]
    outgoing_count = db.execute(
        "SELECT count(*) FROM zulip_outgoing_intents WHERE project_id=%s", (project_id,)
    ).fetchone()[0]

    subjects = {102: ""}

    async def request(_account, method, path, query, **_kwargs):
        assert method == "GET"
        if path == "/server_settings":
            return {"zulip_feature_level": 500}
        if path == "/messages":
            return {
                "messages": [
                    {
                        "id": identifier,
                        "type": "stream",
                        "stream_id": 42,
                        "subject": subjects[identifier],
                    }
                    for identifier in query["message_ids"]
                    if identifier in subjects
                ]
            }
        assert path == "/users/me/42/topics"
        assert query == {"allow_empty_topic_name": True}
        return {"topics": [{"name": ""}, {"name": "General"}]}

    async def repair(apply):
        database = zulip_outgoing.Database(database_url, size=1)
        await database.open()
        try:
            return await empty_topics.reconcile(
                database,
                unittest.mock.Mock(
                    request=unittest.mock.AsyncMock(side_effect=request)
                ),
                project_id,
                uuid.UUID(stream_uuid),
                apply=apply,
            )
        finally:
            await database.close()

    monkeypatch.setattr(empty_topics, "PAGE_SIZE", 1)
    (preview,) = asyncio.run(repair(False))
    assert (preview["checked"], preview["confirmed"], preview["moved"]) == (2, 1, 0)
    assert messages() == initial

    (partial,) = asyncio.run(repair(True))
    assert (partial["confirmed"], partial["moved"], partial["removed"]) == (1, 1, False)
    current = messages()
    assert current["102"]["topic_uuid"] == canonical
    assert current["102"]["uuid"] == initial["102"]["uuid"]
    assert current["102"]["payload"] == initial["102"]["payload"]
    assert not current["102"]["read"] and current["102"]["starred"]
    assert current["103"]["topic_uuid"] == alias
    assert api.get(f"/v1/messenger/drafts/{draft_id}").json()["topic_uuid"] == alias

    subjects[103] = ""
    (complete,) = asyncio.run(repair(True))
    assert (complete["confirmed"], complete["moved"], complete["removed"]) == (
        1,
        1,
        True,
    )
    assert messages()["103"]["topic_uuid"] == canonical
    assert messages()["104"]["topic_uuid"] == initial["104"]["topic_uuid"]
    assert api.get(f"/v1/messenger/stream_topics/{alias}").status_code == 404
    saved_draft = api.get(f"/v1/messenger/drafts/{draft_id}").json()
    assert saved_draft["topic_uuid"] == canonical
    assert saved_draft["payload"]["content"] == "Keep this draft"
    assert (
        db.execute(
            "SELECT count(*) FROM zulip_outgoing_intents WHERE project_id=%s",
            (project_id,),
        ).fetchone()[0]
        == outgoing_count
    )
    assert asyncio.run(repair(True)) == []
