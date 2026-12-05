# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import types
import uuid as sys_uuid
from unittest import mock

from restalchemy.dm import filters

from workspace.messenger_api.api import author_profiles
from workspace.messenger_api.dm import models


def test_author_profiles_read_distinct_authors_once(monkeypatch):
    author = sys_uuid.uuid4()
    other_author = sys_uuid.uuid4()
    profile = types.SimpleNamespace(
        uuid=author,
        first_name="Quiet",
        last_name="Reader",
        username="reader",
        avatar=models.build_workspace_user_default_avatar(author),
    )
    objects = mock.Mock()
    objects.get_all.return_value = [profile]
    monkeypatch.setattr(
        author_profiles.models, "WorkspaceUser", types.SimpleNamespace(objects=objects)
    )
    messages = [
        {"author_uuid": str(author)},
        {"author_uuid": str(other_author)},
        {"author_uuid": str(author)},
    ]

    author_profiles.hydrate(messages)

    objects.get_all.assert_called_once_with(
        filters={"uuid": filters.In({author, other_author})}
    )
    assert (
        messages[0]["author_profile"]
        == messages[2]["author_profile"]
        == {
            "display_name": "Quiet Reader",
            "avatar": profile.avatar,
        }
    )
    assert "author_profile" not in messages[1]
