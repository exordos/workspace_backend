# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""Admission for topic-independent calls. Lock the link before its current meet."""

import secrets
import typing
import unicodedata
import uuid

import restalchemy.common.exceptions as exceptions

import workspace.calls_api.media as media
import workspace.calls_api.models as models
import workspace.calls_api.store as store


def unavailable() -> exceptions.NotFoundError:
    return exceptions.NotFoundError(path="call")


def require_enabled() -> None:
    config = media.settings()
    if not config.allow_creation or not config.allow_links:
        raise models.MediaUnavailable()


def create(
    session: typing.Any, project: uuid.UUID, owner: uuid.UUID, guests: bool
) -> uuid.UUID:
    identifier = uuid.uuid4()
    if not session.execute(
        """INSERT INTO calls_links(uuid,project_id,owner_user_uuid,allow_guests)
        SELECT %s,project_id,user_uuid,%s FROM calls_project_users
        WHERE project_id=%s AND user_uuid=%s RETURNING uuid""",
        (identifier, guests, project, owner),
    ).fetchone():
        raise unavailable()
    return identifier


def resolve(session: typing.Any, identifier: uuid.UUID, *, lock: bool) -> models.Link:
    row = session.execute(
        """SELECT v.* FROM calls_visible_links v JOIN calls_links l USING (uuid)
        WHERE l.uuid=%s AND NOT l.revoked"""
        + (" FOR UPDATE OF l" if lock else ""),
        (identifier,),
    ).fetchone()
    if not row:
        raise unavailable()
    return models.Link(**row)


def _current(session: typing.Any, link: models.Link) -> uuid.UUID:
    row = session.execute(
        "SELECT uuid FROM calls_meets WHERE link_uuid=%s AND NOT superseded FOR UPDATE",
        (link.uuid,),
    ).fetchone()
    if row:
        if store._lock(session, row["uuid"]) or store.recover_link_room(
            session, row["uuid"]
        ):
            return row["uuid"]
        session.execute(
            "UPDATE calls_meets SET superseded=true WHERE uuid=%s", (row["uuid"],)
        )
    identifier = uuid.uuid4()
    session.execute(
        "INSERT INTO calls_meets(uuid,project_id,link_uuid) VALUES (%s,%s,%s)",
        (identifier, link.project_id, link.uuid),
    )
    return identifier


def _member_name(session: typing.Any, link: models.Link, user: uuid.UUID) -> str:
    row = session.execute(
        """SELECT COALESCE(NULLIF(trim(concat_ws(' ',u.first_name,u.last_name)),''),u.username) AS name
        FROM calls_project_users p JOIN m_workspace_users u ON u.uuid=p.user_uuid
        WHERE p.project_id=%s AND p.user_uuid=%s""",
        (link.project_id, user),
    ).fetchone()
    if not row:
        raise unavailable()
    return row["name"]


def _guest_name(session: typing.Any, link: models.Link, name: object) -> str:
    if not link.allow_guests:
        raise unavailable()
    if (
        not isinstance(name, str)
        or not 1 <= len(name.strip()) <= 64
        or any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in name)
    ):
        raise exceptions.ValidationErrorException()
    # Each guest join creates a fresh identity. Limit churn per link.
    if not session.execute(
        """UPDATE calls_links SET
          guest_joins=CASE WHEN guest_window<=statement_timestamp()-interval '1 minute' THEN 1 ELSE guest_joins+1 END,
          guest_window=CASE WHEN guest_window<=statement_timestamp()-interval '1 minute' THEN statement_timestamp() ELSE guest_window END
        WHERE uuid=%s AND (guest_joins<60 OR guest_window<=statement_timestamp()-interval '1 minute')
        RETURNING uuid""",
        (link.uuid,),
    ).fetchone():
        raise models.GrantLimitReached()
    return name.strip()


def join(
    session: typing.Any,
    request: typing.Any,
    context: typing.Any,
    link: models.Link,
    device: uuid.UUID,
    fields: dict,
) -> tuple:
    require_enabled()
    guest = context.project_id is None
    order = None
    if guest:
        if "Authorization" in request.headers or fields.keys() != {"name"}:
            raise exceptions.ValidationErrorException()
        name = _guest_name(session, link, fields["name"])
    else:
        if "join_order" in fields:
            order = fields.pop("join_order")
            if type(order) is not int or not 1 <= order < 2**53:
                raise exceptions.ValidationErrorException()
        if fields:
            raise exceptions.ValidationErrorException()
        if context.project_id != link.project_id:
            raise unavailable()
        name = _member_name(session, link, context.user_uuid)
    identifier = _current(session, link)
    headers = {"Cache-Control": "no-store"}
    guest_token = "wsg_" + secrets.token_urlsafe(32) if guest else None
    # Retain only the meeting-specific identity, never the bearer itself.
    user = uuid.uuid5(identifier, guest_token) if guest_token else context.user_uuid
    meet = models.Meet(uuid=identifier, project_id=link.project_id, user_uuid=user)
    generation = store.join(session, meet, device, link_guest=guest, join_order=order)
    identity = store.link_identity(guest, generation)
    result = media.credentials(meet, device, generation, identity=identity, name=name)
    result.update(
        meet_uuid=str(identifier),
        identity=identity,
        can_end=not guest and user == link.owner_user_uuid,
    )
    if guest_token:
        result["guest_token"] = guest_token
    headers["ETag"] = f'"{generation}"'
    return result, 200, headers


def for_action(
    session: typing.Any, request: typing.Any, context: typing.Any, identifier: uuid.UUID
) -> models.Meet | None:
    row = session.execute(
        "SELECT project_id FROM calls_meets WHERE uuid=%s AND link_uuid IS NOT NULL",
        (identifier,),
    ).fetchone()
    if not row:
        return None
    if context.project_id is None:
        guest_token = request.environ.get("workspace.guest_token")
        if not guest_token:
            raise unavailable()
        user = uuid.uuid5(identifier, guest_token)
    elif context.project_id == row["project_id"]:
        user = context.user_uuid
    else:
        raise unavailable()
    return models.Meet(uuid=identifier, project_id=row["project_id"], user_uuid=user)


def end(session: typing.Any, meet: models.Meet, owner: uuid.UUID) -> None:
    # Invalidating the grants here also fences in-flight handshakes. The
    # attendance worker disconnects current peers and retries media failures.
    if not session.execute(
        """UPDATE calls_meets m SET superseded=true,updated_at=statement_timestamp()
        FROM calls_links l WHERE m.uuid=%s AND m.link_uuid=l.uuid AND l.owner_user_uuid=%s
        AND l.project_id=%s AND EXISTS (SELECT FROM calls_project_users u
           WHERE u.project_id=l.project_id AND u.user_uuid=l.owner_user_uuid AND u.created_at<=l.created_at)
        RETURNING m.uuid""",
        (meet.uuid, owner, meet.project_id),
    ).fetchone():
        raise unavailable()
