# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import asyncio
import unittest.mock
import uuid

from workspace.bridges.zulip import empty_topics
from workspace.bridges.zulip import outgoing_operations


def test_repair_requires_support_for_empty_subjects_as_well_as_message_ids():
    accounts = [
        {"settings": {"server_url": url}}
        for url in ("https://legacy.example.test", "https://modern.example.test")
    ]
    db = unittest.mock.Mock(sql=unittest.mock.AsyncMock(return_value=accounts))
    http = unittest.mock.Mock(
        request=unittest.mock.AsyncMock(
            side_effect=[{"zulip_feature_level": 333}, {"zulip_feature_level": 334}]
        )
    )
    pair = {"provider_uuid": uuid.uuid4(), "stream_uuid": uuid.uuid4()}
    supported = asyncio.run(
        empty_topics.supported_accounts(db, http, uuid.uuid4(), pair, {})
    )
    assert supported == [accounts[1]]


def test_only_same_channel_empty_subjects_confirm_a_placement():
    placements = [{"provider_id": str(identifier)} for identifier in range(1, 6)] + [
        {"provider_id": None}
    ]
    first = [
        {"id": 1, "type": "stream", "stream_id": 42, "subject": ""},
        {"id": 2, "type": "stream", "stream_id": 42, "subject": "general chat"},
        {"id": 3, "type": "stream", "stream_id": 43, "subject": ""},
        {"id": 4, "type": "private", "subject": ""},
    ]
    second = [{"id": 5, "type": "stream", "stream_id": 42, "subject": ""}]
    http = unittest.mock.Mock(
        request=unittest.mock.AsyncMock(
            side_effect=[{"messages": first}, {"messages": second}]
        )
    )
    accounts = [{"uuid": "first"}, {"uuid": "second"}]
    verified = asyncio.run(
        empty_topics.confirm_placements(http, accounts, 42, placements)
    )
    assert verified == [placements[0], placements[4]]
    assert http.request.await_args_list[1].args[3]["message_ids"] == [5]


def test_topic_catalog_must_confirm_empty_subject_and_preserve_explicit_alias():
    http = unittest.mock.Mock(
        request=unittest.mock.AsyncMock(
            side_effect=[
                {"topics": [{"name": ""}]},
                {"topics": [{"name": "General Chat"}]},
            ]
        )
    )
    accounts = [{"uuid": "first"}, {"uuid": "second"}]
    assert not asyncio.run(empty_topics.confirm_alias(http, accounts, 42))


def test_unavailable_catalog_does_not_confirm_alias():
    http = unittest.mock.Mock(
        request=unittest.mock.AsyncMock(
            side_effect=outgoing_operations.ApiError(400, {}, "GET")
        )
    )
    assert not asyncio.run(empty_topics.confirm_alias(http, [{"uuid": "member"}], 42))
