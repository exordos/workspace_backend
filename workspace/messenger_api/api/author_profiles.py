# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import typing
import uuid as sys_uuid

from restalchemy.dm import filters

from workspace.messenger_api.dm import models


def hydrate(messages: list[dict[str, typing.Any]]) -> None:
    """Attach display fields after message visibility has been resolved."""
    authors = {sys_uuid.UUID(str(message["author_uuid"])) for message in messages}
    if not authors:
        return

    profiles = {}
    for user in models.WorkspaceUser.objects.get_all(
        filters={"uuid": filters.In(authors)}
    ):
        name = " ".join(part for part in (user.first_name, user.last_name) if part)
        profiles[str(user.uuid)] = {
            "display_name": name or user.username.partition("@")[0],
            "avatar": user.avatar,
        }

    for message in messages:
        profile = profiles.get(str(message["author_uuid"]))
        if profile is not None:
            message["author_profile"] = profile


def hydrate_events(events: list[dict[str, typing.Any]]) -> None:
    hydrate(
        [
            event["payload"]
            for event in events
            if event.get("object_type") == "message"
            and event["action"] in {"created", "updated", "read"}
        ]
    )
