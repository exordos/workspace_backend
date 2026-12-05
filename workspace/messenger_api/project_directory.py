# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import collections.abc
import typing
import uuid as sys_uuid

import requests
from oslo_config import cfg
from restalchemy.common import exceptions as ra_exc


class ProjectDirectoryUnavailable(ra_exc.RestAlchemyException):
    code = 503
    message = "IAM project membership is temporarily unavailable."


def filter_events(
    events: list[dict[str, typing.Any]],
    members: collections.abc.Callable[[], frozenset[sys_uuid.UUID]],
) -> list[dict[str, typing.Any]]:
    if not any(event["payload"]["kind"] == "user.updated" for event in events):
        return events
    allowed = {str(user_uuid) for user_uuid in members()}
    return [
        event
        for event in events
        if event["payload"]["kind"] != "user.updated"
        or str(event["payload"]["uuid"]) in allowed
    ]


def get_members(token: str, project_id: sys_uuid.UUID) -> frozenset[sys_uuid.UUID]:
    try:
        iam_base, _ = cfg.CONF.iam.iam_endpoint.rsplit("/clients/", 1)
        url = f"{iam_base}/projects/{project_id}/members/"
        response = requests.get(
            url,
            params={"fields": "uuid"},
            headers={"Authorization": f"Bearer {token}"},
            allow_redirects=False,
            timeout=5,
        )
        if response.status_code in (401, 403):
            return frozenset()
        if response.status_code != 200:
            raise ProjectDirectoryUnavailable()
        members = response.json()
        if not isinstance(members, list):
            raise ProjectDirectoryUnavailable()
        return frozenset(sys_uuid.UUID(str(member["uuid"])) for member in members)
    except (requests.RequestException, ValueError, TypeError, KeyError) as error:
        raise ProjectDirectoryUnavailable() from error


def event_members(
    token: str | None, project_id: sys_uuid.UUID
) -> frozenset[sys_uuid.UUID]:
    if not token:
        return frozenset()
    try:
        return get_members(token, project_id)
    except ProjectDirectoryUnavailable:
        # Chat events stay available during an IAM outage. Full-profile
        # events resume only when membership can be established again.
        return frozenset()
