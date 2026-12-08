# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0.

import datetime

from oslo_config import cfg

from workspace.common import mutation_journal_opts
from workspace.tests.integration import conftest
from workspace.tests.integration import test_messenger_v2 as native
from workspace.tests.integration import test_mutation_journal as journal


conversation = journal.conversation


def test_recount_preserves_folder_item_timestamps_and_publication(
    api, db, conversation
):
    stream, messages, peer = conversation
    cfg.CONF.set_override("enabled", False, group=mutation_journal_opts.DOMAIN)
    custom = api.post(
        native.FOLDERS, user=peer, json={"title": "Another folder"}
    ).json()
    native._drain()
    all_chats = "00000000-0000-0000-0000-000000000000"
    item_id = "00" + stream["uuid"][2:]
    item_path = native.FOLDER_ITEMS + item_id
    folder_path = native.FOLDERS + all_chats
    for action in ("pin", "unpin"):
        response = api.post(f"{item_path}/actions/{action}/invoke", user=peer)
        assert response.status_code == 200, response.text
        edit = response.json()
        immediate = api.get(item_path, user=peer).json()
        assert bool(edit.get("pinned_at")) == (action == "pin")
        assert edit["updated_at"] == immediate["updated_at"]
        if action == "pin":
            assert edit["updated_at"] == edit["pinned_at"]
        native._drain()
        before = api.get(item_path, user=peer).json()
        assert bool(before.get("pinned_at")) == (action == "pin")
        cursor = db.execute(
            "SELECT max(epoch_version) FROM m_workspace_visible_events WHERE project_id=%s AND user_uuid=%s",
            (api.project_id, peer),
        ).fetchone()[0]
        message = messages[0 if action == "pin" else 1]
        response = api.post(
            f"{native.MESSAGES}{message['uuid']}/actions/read/invoke", user=peer
        )
        assert response.status_code == 200, response.text
        native._drain()
        item = api.get(item_path, user=peer).json()
        folder = api.get(folder_path, user=peer).json()
        nested = next(
            entry for entry in folder["folder_items"] if entry["uuid"] == item_id
        )
        assert nested["folder_uuid"] == item["folder_uuid"] == all_chats
        assert item["updated_at"] > before["updated_at"]
        # Nested snapshot timestamps are naive UTC; item resources use UTC with Z.
        nested_time = datetime.datetime.fromisoformat(nested["updated_at"]).replace(
            tzinfo=datetime.timezone.utc
        )
        assert nested_time == datetime.datetime.fromisoformat(
            item["updated_at"].replace("Z", "+00:00")
        )
        for key in ("unread_count", "active_unread_count", "passive_unread_count"):
            assert nested[key] == item[key]
        assert item["unread_count"] == before["unread_count"] - 1
        published = dict(
            db.execute(
                "SELECT payload->>'uuid', payload FROM m_workspace_visible_events "
                "WHERE project_id=%s AND user_uuid=%s AND epoch_version>%s "
                "AND payload->>'kind'='folder.updated' ORDER BY epoch_version",
                (api.project_id, peer, cursor),
            ).fetchall()
        )
        expected = []
        for entry in folder["folder_items"]:
            event_item = dict(entry)
            for key in ("created_at", "updated_at"):
                stamp = datetime.datetime.fromisoformat(entry[key])
                assert stamp.tzinfo is None
                event_item[key] = stamp.isoformat(timespec="microseconds") + "Z"
            expected.append(event_item)
        assert published[all_chats]["folder_items"] == expected
        assert published[custom["uuid"]]["folder_items"] == []


def test_recount_does_not_rewrite_stable_items_or_unchanged_custom_folder(
    api, db, conversation
):
    stream, _, peer = conversation
    custom = api.post(native.FOLDERS, user=peer, json={"title": "Unrelated"}).json()
    native._drain()

    def versions():
        items = db.execute(
            "SELECT uuid, xmin::text FROM messenger_folder_items WHERE project_id=%s AND user_uuid=%s "
            "AND automatic ORDER BY uuid",
            (api.project_id, peer),
        ).fetchall()
        assert len(items) >= 2
        folder = db.execute(
            "SELECT snapshot_version FROM messenger_user_folder_bindings WHERE project_id=%s "
            "AND user_uuid=%s AND folder_uuid=%s",
            (api.project_id, peer, custom["uuid"]),
        ).fetchone()
        return items, folder

    before = versions()
    db.execute(
        "SELECT messenger_queue_counters(%s,%s,%s,%s)",
        (api.project_id, peer, stream["uuid"], stream["default_topic_uuid"]),
    )
    native._drain()
    assert versions() == before


def test_folder_item_timestamps_survive_migration_rollback_and_reapply(
    api, db, conversation
):
    stream, _, peer = conversation
    item_id = "00" + stream["uuid"][2:]
    item_path = native.FOLDER_ITEMS + item_id
    before = api.get(item_path, user=peer).json()
    filename = "0317-Share-automatic-folder-item-refresh-timestamps-573199.py"
    migration = conftest.DataMigration(filename)
    migration.rollback_migration(filename)
    try:
        assert api.get(item_path, user=peer).json() == before
    finally:
        migration.apply_migration(filename)
    assert api.get(item_path, user=peer).json() == before
    db.execute(
        "SELECT messenger_queue_counters(%s,%s,%s,%s)",
        (api.project_id, peer, stream["uuid"], stream["default_topic_uuid"]),
    )
    native._drain()
    refreshed = api.get(item_path, user=peer).json()
    assert refreshed.pop("updated_at") > before.pop("updated_at")
    assert refreshed == before


def test_parent_counters_use_cached_children_outside_the_dirty_topic(
    api, db, conversation
):
    stream, _, peer = conversation
    topic = api.post(
        native.STREAM_TOPICS,
        json={"stream_uuid": stream["uuid"], "name": "Other topic"},
    )
    assert topic.status_code == 201, topic.text
    sibling = conftest.seed_user_stream(db, api.project_id, peer, "Other stream")
    native._drain()
    # These children have no messages. Distinct cached values expose any
    # parent recount that traverses message facts or counts nonempty children.
    db.execute(
        "UPDATE messenger_user_topic_bindings SET unread_count=7, "
        "active_unread_count=3, passive_unread_count=4 "
        "WHERE project_id=%s AND user_uuid=%s AND topic_uuid=%s",
        (api.project_id, peer, topic.json()["uuid"]),
    )
    db.execute(
        "UPDATE messenger_stream_bindings SET unread_count=19, "
        "active_unread_count=11, passive_unread_count=8 "
        "WHERE project_id=%s AND user_uuid=%s AND stream_uuid=%s",
        (api.project_id, peer, sibling),
    )
    db.execute(
        "SELECT messenger_queue_counters(%s,%s,%s,%s)",
        (api.project_id, peer, stream["uuid"], stream["default_topic_uuid"]),
    )
    native._drain()
    # The dirty topic has two active unread messages from the conversation.
    parent = api.get(native.STREAMS + stream["uuid"], user=peer).json()
    assert (
        parent["unread_count"],
        parent["active_unread_count"],
        parent["passive_unread_count"],
    ) == (9, 5, 4)
    folder = api.get(
        native.FOLDERS + "00000000-0000-0000-0000-000000000000", user=peer
    ).json()
    assert folder["unread_count"] == 16
    assert {
        row["stream_uuid"]: row["active_unread_count"] for row in folder["folder_items"]
    } == {stream["uuid"]: 5, sibling: 11}
