# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""LiveKit credentials and room-scoped server requests."""

import logging
import time
import typing
import uuid

import jwt
import requests
from oslo_config import cfg

import workspace.calls_api.models as models


def register_opts(conf: cfg.ConfigOpts) -> None:
    conf.register_opts(
        [
            cfg.StrOpt("rtc-url", default=""),
            cfg.StrOpt("service-url", default=""),
            cfg.StrOpt("api-key", default="", secret=True),
            cfg.StrOpt("api-secret", default="", secret=True),
            cfg.BoolOpt("allow-creation", default=False),
            cfg.BoolOpt("allow-links", default=False),
            cfg.IntOpt("project-room-limit", default=256, min=1),
            cfg.IntOpt("project-grant-limit", default=256, min=1),
            cfg.IntOpt("user-grant-limit", default=32, min=1),
        ],
        "calls",
    )


def settings() -> typing.Any:
    try:
        options = cfg.CONF.calls
    except cfg.NoSuchOptError as exc:
        raise models.MediaUnavailable() from exc
    if not (
        options.api_key
        and options.api_secret
        and options.service_url
        and options.rtc_url.startswith("wss://")
    ):
        raise models.MediaUnavailable()
    return options


def _token(video: dict, **claims: str) -> str:
    config = settings()
    now = int(time.time())
    return jwt.encode(
        {"iss": config.api_key, "nbf": now, "exp": now + 45, "video": video, **claims},
        config.api_secret,
        algorithm="HS256",
    )


def credentials(
    meet: models.Meet,
    device: uuid.UUID,
    generation: uuid.UUID,
    *,
    identity: str | None = None,
    name: str | None = None,
) -> dict:
    token = _token(
        {
            "room": str(meet.uuid),
            "roomJoin": True,
            "canSubscribe": True,
            "canPublish": True,
            "canPublishSources": ["microphone", "camera", "screen_share"],
            "canPublishData": False,
            "canUpdateOwnMetadata": False,
        },
        sub=identity or f"{meet.user_uuid}:{device}:{generation}",
        **({"name": name} if name else {}),
    )
    return {"rtc_url": settings().rtc_url, "access_token": token}


def decode(token: str) -> dict:
    config = settings()
    return jwt.decode(
        token,
        config.api_secret,
        algorithms=["HS256"],
        issuer=config.api_key,
        options={"require": ["exp", "iss"]},
    )


def _room_request(method: str, **fields: str) -> dict:
    room = fields.get("room")
    token = _token({"room": room, "roomAdmin": True} if room else {"roomList": True})
    try:
        response = requests.post(
            settings().service_url.rstrip("/") + "/twirp/livekit.RoomService/" + method,
            json=fields,
            headers={"Authorization": f"Bearer {token}"},
            timeout=3,
            allow_redirects=False,
        )
        if (
            room
            and response.status_code == 404
            and response.json()["code"] == "not_found"
        ):
            return {}
        if response.status_code != 200:
            raise models.MediaUnavailable()
        result = response.json()
        if not isinstance(result, dict):
            raise models.MediaUnavailable()
        return result
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise models.MediaUnavailable() from exc


def disconnect(meet_uuid: uuid.UUID, identity: str) -> None:
    _room_request("RemoveParticipant", room=str(meet_uuid), identity=identity)


def participant_info(meet_uuid: uuid.UUID, identity: str) -> dict:
    return _room_request("GetParticipant", room=str(meet_uuid), identity=identity)


def current_sid(meet_uuid: uuid.UUID, identity: str) -> str | None:
    return participant_info(meet_uuid, identity).get("sid")


def room_participants(meet_uuid: uuid.UUID) -> list[dict]:
    return _room_request("ListParticipants", room=str(meet_uuid)).get(
        "participants", []
    )


def participants() -> dict[uuid.UUID, dict[str, str] | None]:
    """Read the dedicated media service, including arrivals without webhooks."""
    online: dict[uuid.UUID, dict[str, str] | None] = {}
    for room in _room_request("ListRooms").get("rooms", []):
        try:
            meet_uuid = uuid.UUID(room["name"])
        except (KeyError, ValueError):
            continue
        try:
            roster = room_participants(meet_uuid)
        except models.MediaUnavailable:
            # One failed room lookup must not block removals in other rooms.
            logging.getLogger(__name__).warning("Will retry call roster lookup")
            online[meet_uuid] = None
            continue
        online[meet_uuid] = {
            participant["identity"]: participant["sid"] for participant in roster
        }
    return online
