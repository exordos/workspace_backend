# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""One locked meet row serializes grants, disconnects and media events."""

import logging
import typing
import uuid

import restalchemy.common.contexts as contexts
import restalchemy.common.exceptions as exceptions

import workspace.calls_api.media as media
import workspace.calls_api.models as models
from workspace.messenger_api import events


def create(session: typing.Any, meet: models.Meet) -> None:
    inserted = session.execute(
        """
        INSERT INTO calls_meets (uuid, project_id, topic_uuid)
        VALUES (%s, %s, %s) ON CONFLICT (uuid) DO NOTHING RETURNING uuid
        """,
        (meet.uuid, meet.project_id, meet.topic_uuid),
    ).fetchone()
    if not inserted:
        raise models.UUIDConflict()


def _lock(session: typing.Any, meet_uuid: uuid.UUID) -> bool:
    # Check the deadline after acquiring the lock, even if the request waited.
    session.execute(
        "SELECT uuid FROM calls_meets WHERE uuid = %s FOR UPDATE", (meet_uuid,)
    )
    return (
        session.execute(
            """SELECT 1 FROM calls_active_meets a JOIN calls_meets m USING (uuid) WHERE uuid = %s
            AND (a.topic_uuid IS NOT NULL OR m.link_uuid IS NOT NULL)""",
            (meet_uuid,),
        ).fetchone()
        is not None
    )


def _empty_if_last(session: typing.Any, meet_uuid: uuid.UUID) -> None:
    session.execute(
        """
        UPDATE calls_meets SET empty_since = statement_timestamp(),
                               updated_at = statement_timestamp()
        WHERE uuid = %s AND empty_since IS NULL AND NOT EXISTS (
            SELECT FROM calls_connections
            WHERE meet_uuid = %s AND participant_sid IS NOT NULL
        )
        """,
        (meet_uuid, meet_uuid),
    )


def join(
    session: typing.Any,
    meet: models.Meet,
    device: uuid.UUID,
    invite_uuid: uuid.UUID | None = None,
    *,
    link_guest: bool | None = None,
    join_order: int | None = None,
) -> uuid.UUID:
    # Retire the row transactionally. A refusal rolls it back, so postpone the
    # irreversible media disconnect until the replacement has been admitted.
    previous = _take_grant(session, meet, device)
    # A browser timeout cannot cancel a POST already on its way to the
    # server. Never replace a newer live member grant with an older retry.
    if (
        previous
        and previous["join_order"] is not None
        and (join_order is None or join_order <= previous["join_order"])
    ):
        raise models.ReplacedGrant()
    if invite_uuid is not None:
        _check_invite(session, meet, invite_uuid)
    if not previous:
        # Only a new slot can increase project usage. No media I/O under this lock.
        session.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"calls:{meet.project_id}",),
        )
    usage = session.execute(
        """SELECT count(*) AS project_total,
                  count(*) FILTER (WHERE c.user_uuid = %s) AS user_total,
                  count(*) FILTER (WHERE c.user_uuid = %s AND c.meet_uuid = %s) AS devices
           FROM calls_connections c JOIN calls_meets m ON m.uuid = c.meet_uuid
           WHERE m.project_id = %s""",
        (meet.user_uuid, meet.user_uuid, meet.uuid, meet.project_id),
    ).fetchone()
    options = media.settings()
    if (
        usage["devices"] >= 8
        or usage["user_total"] >= options.user_grant_limit
        or usage["project_total"] >= options.project_grant_limit
    ):
        raise models.GrantLimitReached()
    # LiveKit keeps empty rooms for a minute. Also cover a handshake that
    # arrives near the end of the grant lifetime without a joined webhook.
    if (
        not previous
        and session.execute(
            """SELECT 1 FROM calls_meets
           WHERE project_id = %s AND uuid <> %s AND last_grant_at IS NOT NULL
             AND (empty_since IS NULL
                  OR empty_since > statement_timestamp() - interval '60 seconds'
                  OR last_grant_at > statement_timestamp() - interval '120 seconds')
           OFFSET %s LIMIT 1""",
            (meet.project_id, meet.uuid, options.project_room_limit - 1),
        ).fetchone()
    ):
        raise models.GrantLimitReached()
    generation = uuid.uuid4()
    if link_guest is not None:
        if (
            link_guest
            and session.execute(
                "SELECT 1 FROM calls_connections WHERE meet_uuid=%s AND link_guest OFFSET 31 LIMIT 1",
                (meet.uuid,),
            ).fetchone()
        ):
            raise models.GrantLimitReached()
        session.execute(
            """INSERT INTO calls_connections
            (meet_uuid, user_uuid, device_uuid, generation, link_guest, join_order)
            VALUES (%s,%s,%s,%s,%s,%s)""",
            (meet.uuid, meet.user_uuid, device, generation, link_guest, join_order),
        )
    else:
        _topic_grant(session, meet, device, generation, invite_uuid)
    session.execute(
        "UPDATE calls_meets SET last_grant_at = statement_timestamp() WHERE uuid = %s",
        (meet.uuid,),
    )
    if previous:
        media.disconnect(meet.uuid, _identity(previous))
        _empty_if_last(session, meet.uuid)
    return generation


def _topic_grant(
    session: typing.Any,
    meet: models.Meet,
    device: uuid.UUID,
    generation: uuid.UUID,
    invite_uuid: uuid.UUID | None,
) -> None:
    inserted = session.execute(
        """
        INSERT INTO calls_connections
            (meet_uuid, user_uuid, device_uuid, generation, membership_uuid, membership_generation, invite_uuid)
        SELECT m.uuid, %s, %s, %s, b.membership_uuid, b.membership_generation,
               CASE WHEN b.membership_uuid IS NULL THEN %s::uuid END
        FROM calls_meets m LEFT JOIN calls_memberships b ON b.meet_uuid = m.uuid AND b.user_uuid = %s
        WHERE m.uuid = %s AND m.project_id = %s
          AND (b.membership_uuid IS NOT NULL OR %s::uuid IS NOT NULL)
        RETURNING generation
        """,
        (
            meet.user_uuid,
            device,
            generation,
            invite_uuid,
            meet.user_uuid,
            meet.uuid,
            meet.project_id,
            invite_uuid,
        ),
    ).fetchone()
    if not inserted:
        raise exceptions.NotFoundError(path=str(meet.uuid))
    _accept(session, meet, invite_uuid)


def _take_grant(
    session: typing.Any, meet: models.Meet, device: uuid.UUID
) -> dict | None:
    if not _lock(session, meet.uuid):
        raise exceptions.NotFoundError(path=str(meet.uuid))
    return session.execute(
        """DELETE FROM calls_connections
           WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s
           RETURNING user_uuid, device_uuid, generation, membership_uuid, invite_uuid, link_guest, join_order""",
        (meet.uuid, meet.user_uuid, device),
    ).fetchone()


def leave(
    session: typing.Any,
    meet: models.Meet,
    device: uuid.UUID,
    match: str,
    *,
    guest: bool = False,
) -> None:
    previous = _take_grant(session, meet, device)
    if guest and not previous:
        # A webhook may already have retired this admission. A live admission
        # under another identity or device must never look like a successful exit.
        if session.execute(
            "SELECT 1 FROM calls_connections WHERE meet_uuid=%s AND generation::text=%s",
            (meet.uuid, match.strip('"')),
        ).fetchone():
            raise exceptions.NotFoundError(path="call")
    if previous:
        if match != f'"{previous["generation"]}"':
            raise models.ReplacedGrant()
        media.disconnect(meet.uuid, _identity(previous))
        _empty_if_last(session, meet.uuid)


def _key(session: typing.Any, room: uuid.UUID, identity: str) -> tuple | None:
    # Public link rooms must not disclose Workspace account or device IDs.
    parts = identity.split(":")
    if len(parts) == 2 and parts[0] in ("member", "guest"):
        row = session.execute(
            """SELECT user_uuid,device_uuid,generation FROM calls_connections
            WHERE meet_uuid=%s AND generation=%s AND link_guest=%s""",
            (room, uuid.UUID(parts[1]), parts[0] == "guest"),
        ).fetchone()
        if row:
            return room, row["user_uuid"], row["device_uuid"], row["generation"]
    elif len(parts) == 3:
        return (room, *map(uuid.UUID, parts))
    return None


def _permitted(
    session: typing.Any, meet_uuid: uuid.UUID, identity: str, *, require_active: bool
) -> bool:
    key = _key(session, meet_uuid, identity)
    if not key:
        return False
    return (
        session.execute(
            """
            SELECT 1 FROM calls_permitted_grants
            WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s AND generation = %s
              AND (NOT %s OR EXISTS (SELECT FROM calls_active_meets WHERE uuid = meet_uuid))
            """,
            (*key, require_active),
        ).fetchone()
        is not None
    )


def admitted(session: typing.Any, claims: dict) -> bool:
    video = claims["video"]
    if (
        claims["sub"].startswith(("guest:", "member:"))
        and not media.settings().allow_links
    ):
        return False
    return bool(video.get("roomJoin")) and _permitted(
        session, uuid.UUID(video["room"]), claims["sub"], require_active=True
    )


def _timely(session: typing.Any, room: uuid.UUID, participant: dict) -> bool:
    joined = int(participant.get("joined_at_ms") or 0)
    return (
        joined > 0
        and session.execute(
            """SELECT 1 FROM calls_meets WHERE uuid = %s
        AND to_timestamp(%s / 1000.0) < empty_since + interval '60 seconds'""",
            (room, joined),
        ).fetchone()
        is not None
    )


def recover_link_room(session: typing.Any, room: uuid.UUID) -> bool:
    # Under the meet lock, check one live roster before replacing a room.
    # A failed lookup must leave the pending meeting intact for a retry.
    grants = session.execute(
        """SELECT c.* FROM calls_connections c JOIN calls_permitted_grants g
        USING (meet_uuid, user_uuid, device_uuid, generation) WHERE meet_uuid=%s""",
        (room,),
    ).fetchall()
    if not grants:
        return False
    pending = {_identity(row): row for row in grants}
    for participant in media.room_participants(room):
        grant = pending.get(participant["identity"])
        if grant and _timely(session, room, participant):
            key = (room, grant["user_uuid"], grant["device_uuid"], grant["generation"])
            _joined(session, key, participant["sid"])
            return True
    return False


def _check_deadline(session: typing.Any, room: uuid.UUID, identity: str) -> None:
    """Under the meet lock, accept only an existing, timely media connection."""
    key = _key(session, room, identity)
    if not key:
        return
    participant = media.participant_info(room, identity)
    if participant:
        if _timely(session, room, participant):
            _joined(session, key, participant["sid"])
            return
        media.disconnect(room, identity)
    _remove(session, key)


def _attendance(row: dict, sid: str | None) -> None:
    """Repair dropped events without overwriting a newer join, leave or replacement."""
    if (
        sid == row["participant_sid"]
        and row["missing_since"] is None
        and not row["unused"]
        and not row["expired"]
    ):
        return
    room = row["meet_uuid"]
    key = (room, row["user_uuid"], row["device_uuid"], row["generation"])
    with contexts.Context().session_manager() as session:
        if not _lock(session, room):
            identity = _identity(row)
            if _permitted(session, room, identity, require_active=False):
                try:
                    _check_deadline(session, room, identity)
                except models.MediaUnavailable:
                    logging.getLogger(__name__).warning(
                        "Will retry call deadline check"
                    )
            return
        current = session.execute(
            """SELECT participant_sid, missing_since FROM calls_connections
               WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s AND generation = %s""",
            key,
        ).fetchone()
        if (
            not current
            or current["participant_sid"] != row["participant_sid"]
            or current["missing_since"] != row["missing_since"]
        ):
            return
        if sid is not None:
            _joined(session, key, sid)
        elif row["unused"] or row["departed"]:
            # The room may have changed during the scan. Verify the identity
            # once more before retiring an otherwise valid grant.
            try:
                active_sid = media.current_sid(room, _identity(row))
            except models.MediaUnavailable:
                return
            if active_sid:
                _joined(session, key, active_sid)
            else:
                _remove(session, key)
        elif row["missing_since"] is None:
            # Give transient reconnects time to restore a previously confirmed participant.
            session.execute(
                """UPDATE calls_connections SET missing_since = statement_timestamp()
                   WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s AND generation = %s""",
                key,
            )


def _remove(session: typing.Any, key: tuple) -> None:
    session.execute(
        """DELETE FROM calls_connections
           WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s AND generation = %s""",
        key,
    )
    _empty_if_last(session, key[0])


def link_identity(guest: bool, generation: uuid.UUID) -> str:
    return f"{'guest' if guest else 'member'}:{generation}"


def _identity(row: dict) -> str:
    if row.get("link_guest") is not None:
        return link_identity(row["link_guest"], row["generation"])
    identity = f"{row['user_uuid']}:{row['device_uuid']}"
    return (
        f"{identity}:{row['generation']}"
        if row["membership_uuid"] or row.get("invite_uuid")
        else identity
    )


def revoke_invisible() -> None:
    """Revoke lost access independently of room scans. Interleave projects."""
    with contexts.Context().session_manager() as session:
        rows = session.execute(
            """
            SELECT c.* FROM calls_connections c
            JOIN calls_meets m ON m.uuid = c.meet_uuid
            LEFT JOIN calls_permitted_grants g USING (meet_uuid, user_uuid, device_uuid, generation)
            WHERE g.generation IS NULL
            ORDER BY row_number() OVER (PARTITION BY m.project_id ORDER BY c.issued_at)
            """
        ).fetchall()
    for row in rows:
        room = row["meet_uuid"]
        try:
            media.disconnect(room, _identity(row))
        except models.MediaUnavailable:
            logging.getLogger(__name__).warning("Will retry call access revocation")
            continue
        with contexts.Context().session_manager() as session:
            _lock(session, room)
            _remove(
                session,
                (room, row["user_uuid"], row["device_uuid"], row["generation"]),
            )


def reconcile_attendance() -> None:
    """Only apply a roster to grants and deadlines observed before that scan."""
    with contexts.Context().session_manager() as session:
        rows = session.execute(
            """
            SELECT c.*, NOT EXISTS (SELECT FROM calls_active_meets WHERE uuid=c.meet_uuid) AS expired,
                   c.participant_sid IS NULL AND
                       c.issued_at <= statement_timestamp() - interval '60 seconds' AS unused,
                   c.missing_since <= statement_timestamp() - interval '5 seconds' AS departed
            FROM calls_connections c
            """
        ).fetchall()
    try:
        roster = media.participants()
    except models.MediaUnavailable:
        logging.getLogger(__name__).warning("Will retry call inventory")
        return
    for row in rows:
        people = roster.get(row["meet_uuid"], {})
        if people is not None:
            _attendance(row, people.pop(_identity(row), None))

    # A late arrival may have no remaining grant. Recheck after the scan so a
    # participant admitted during inventory is never mistaken for an orphan.
    unknown = {room for room, people in roster.items() if people}
    if not unknown:
        return
    with contexts.Context().session_manager() as session:
        rooms = session.execute(
            "SELECT uuid FROM calls_meets WHERE uuid = ANY(%s)", (list(unknown),)
        ).fetchall()
        pending = [
            (row["uuid"], identity)
            for row in rooms
            for identity in roster[row["uuid"]] or {}
            if not _permitted(session, row["uuid"], identity, require_active=False)
        ]
    for room, identity in pending:
        try:
            media.disconnect(room, identity)
        except models.MediaUnavailable:
            logging.getLogger(__name__).warning("Will retry late participant removal")


def _joined(session: typing.Any, key: tuple, sid: str) -> None:
    session.execute(
        """UPDATE calls_connections SET participant_sid = %s, missing_since = NULL
           WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s AND generation = %s""",
        (sid, *key),
    )
    session.execute(
        """UPDATE calls_meets SET empty_since = NULL, updated_at = statement_timestamp()
           WHERE uuid = %s AND empty_since IS NOT NULL""",
        (key[0],),
    )


def observe(session: typing.Any, event: dict) -> None:
    if event["event"] not in ("participant_joined", "participant_left"):
        return
    meet_uuid = uuid.UUID(event["room"]["name"])
    participant = event["participant"]
    identity = participant["identity"]
    active = _lock(session, meet_uuid)
    if event["event"] == "participant_joined":
        if not _permitted(session, meet_uuid, identity, require_active=False):
            # A proxy-approved handshake can finish after leave or replacement.
            media.disconnect(meet_uuid, identity)
            return
        if not active:
            _check_deadline(session, meet_uuid, identity)
            return
    key = _key(session, meet_uuid, identity)
    if not active or not key:
        return
    sid = participant["sid"]
    current = session.execute(
        """SELECT participant_sid FROM calls_connections
           WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s AND generation = %s""",
        key,
    ).fetchone()
    if not current:
        return
    previous = current["participant_sid"]
    if event["event"] == "participant_joined" and previous in (None, sid):
        _joined(session, key, sid)
        return
    if event["event"] == "participant_left" and previous != sid:
        return
    # Webhooks may arrive out of order across a reconnect. A conflicting
    # join or matching departure needs confirmation from the live room.
    try:
        live_sid = media.current_sid(meet_uuid, identity)
    except models.MediaUnavailable:
        return  # The independent inventory will reconcile this grant.
    if live_sid:
        _joined(session, key, live_sid)
    elif event["event"] == "participant_left":
        _remove(session, key)


def guest_meet(
    session: typing.Any, meet_uuid: uuid.UUID, project: uuid.UUID, user: uuid.UUID
) -> models.Meet:
    row = session.execute(
        """SELECT m.uuid, m.project_id, m.topic_uuid, m.created_at, m.updated_at
           FROM calls_active_meets m
           WHERE m.uuid = %s AND m.project_id = %s AND m.topic_uuid IS NOT NULL
           AND EXISTS (SELECT FROM calls_invites i WHERE i.meet_uuid = m.uuid AND i.invitee_uuid = %s)""",
        (meet_uuid, project, user),
    ).fetchone()
    if not row:
        raise exceptions.NotFoundError(path=str(meet_uuid))
    return models.Meet(user_uuid=user, **row)


def _check_invite(
    session: typing.Any, meet: models.Meet, invite_uuid: uuid.UUID
) -> None:
    row = session.execute(
        """SELECT status, can_join FROM calls_invite_states
           WHERE uuid = %s AND meet_uuid = %s AND project_id = %s AND invitee_uuid = %s""",
        (invite_uuid, meet.uuid, meet.project_id, meet.user_uuid),
    ).fetchone()
    if not row:
        raise exceptions.NotFoundError(path=str(invite_uuid))
    if row["status"] in ("declined", "cancelled"):
        raise models.InviteConflict()
    if not row["can_join"]:
        raise exceptions.NotFoundError(path=str(invite_uuid))


def _send(session: typing.Any, identifier: uuid.UUID, *, created: bool = False) -> None:
    row = session.execute(
        "SELECT * FROM calls_invite_states WHERE uuid = %s", (identifier,)
    ).fetchone()
    events.create_call_invite_event(session, row, created=created)


def _update_invite(session: typing.Any, identifier: uuid.UUID, status: str) -> None:
    session.execute(
        """UPDATE calls_invites SET status = %s, updated_at = statement_timestamp()
           WHERE uuid = %s""",
        (status, identifier),
    )
    _send(session, identifier)


def _accept(
    session: typing.Any, meet: models.Meet, invite_uuid: uuid.UUID | None
) -> None:
    # Joining from the topic or an older missed call also silences a new ring.
    rows = session.execute(
        """SELECT i.uuid, s.can_join, s.status FROM calls_invites i
           JOIN calls_invite_states s USING (uuid)
           WHERE i.meet_uuid = %s AND i.invitee_uuid = %s AND
             (i.status = 'ringing' OR (i.uuid = %s AND i.status = 'missed'))""",
        (meet.uuid, meet.user_uuid, invite_uuid),
    ).fetchall()
    for row in rows:
        accepted = row["can_join"] and (
            row["status"] == "ringing" or row["uuid"] == invite_uuid
        )
        _update_invite(session, row["uuid"], "accepted" if accepted else "missed")


def invite(
    session: typing.Any,
    project: uuid.UUID,
    user: uuid.UUID,
    identifier: uuid.UUID,
    meet_uuid: uuid.UUID,
    invitee: uuid.UUID,
) -> None:
    if (
        not _lock(session, meet_uuid)
        or not session.execute(
            """SELECT 1 FROM calls_meets m JOIN calls_present_members b ON b.meet_uuid = m.uuid
           JOIN calls_project_users p ON p.project_id = m.project_id
           WHERE m.uuid = %s AND m.project_id = %s AND b.user_uuid = %s AND p.user_uuid = %s""",
            (meet_uuid, project, user, invitee),
        ).fetchone()
    ):
        raise exceptions.NotFoundError(path=str(meet_uuid))
    if session.execute(
        """SELECT 1 FROM calls_connections WHERE meet_uuid = %s AND user_uuid = %s
                 AND participant_sid IS NOT NULL
           UNION ALL SELECT 1 FROM calls_invites WHERE uuid = %s""",
        (meet_uuid, invitee, identifier),
    ).fetchone():
        raise models.InviteConflict()
    # Serialize attempts per recipient. The binding's user FK takes KEY SHARE
    # on this parent, so even a first membership must wait for the invite.
    if not session.execute(
        """SELECT 1 FROM messenger_project_users
           WHERE project_id = %s AND user_uuid = %s FOR UPDATE""",
        (project, invitee),
    ).fetchone():
        raise exceptions.NotFoundError(path=str(meet_uuid))
    # An existing binding can be reactivated without rechecking the FK.
    # Lock inactive bindings too, before taking the membership snapshot.
    session.execute(
        """SELECT 1 FROM messenger_stream_bindings b
           JOIN messenger_topics t USING (project_id, stream_uuid)
           JOIN calls_meets m ON m.project_id = t.project_id AND m.topic_uuid = t.uuid
           WHERE m.uuid = %s AND b.user_uuid = %s FOR SHARE OF b""",
        (meet_uuid, invitee),
    )
    if session.execute(
        """SELECT 1 FROM calls_invites i JOIN calls_meets m ON m.uuid = i.meet_uuid
           WHERE m.project_id = %s AND i.invitee_uuid = %s AND i.inviter_uuid = %s
             AND i.created_at > statement_timestamp() - interval '60 seconds'
           OFFSET 4 LIMIT 1""",
        (project, invitee, user),
    ).fetchone():
        raise models.InviteLimitReached()
    previous = session.execute(
        """SELECT i.uuid, s.status FROM calls_invites i JOIN calls_invite_states s USING (uuid)
           WHERE i.meet_uuid = %s AND i.invitee_uuid = %s AND i.status = 'ringing'""",
        (meet_uuid, invitee),
    ).fetchone()
    if previous:
        _update_invite(
            session,
            previous["uuid"],
            "cancelled" if previous["status"] == "ringing" else "missed",
        )
    inserted = session.execute(
        """INSERT INTO calls_invites (uuid, meet_uuid, inviter_uuid, invitee_uuid,
                                      membership_uuid, membership_generation)
           SELECT %s, %s, %s, %s, b.membership_uuid, b.membership_generation
           FROM (SELECT 1) seed LEFT JOIN calls_memberships b ON b.meet_uuid = %s AND b.user_uuid = %s
           ON CONFLICT (uuid) DO NOTHING RETURNING uuid""",
        (identifier, meet_uuid, user, invitee, meet_uuid, invitee),
    ).fetchone()
    if not inserted:
        raise models.InviteConflict()
    _send(session, identifier, created=True)


def stop_ringing(session: typing.Any, invite: models.Invite, status: str) -> None:
    actor = invite.invitee_uuid if status == "declined" else invite.inviter_uuid
    if actor != invite.viewer_uuid:
        raise exceptions.NotFoundError(path=str(invite.uuid))
    if (
        not _lock(session, invite.meet_uuid)
        or not session.execute(
            "SELECT 1 FROM calls_invite_states WHERE uuid = %s AND status = 'ringing'",
            (invite.uuid,),
        ).fetchone()
    ):
        raise models.InviteConflict()
    _update_invite(session, invite.uuid, status)


def expire_invites() -> None:
    with contexts.Context().session_manager() as session:
        pending = session.execute(
            """SELECT i.meet_uuid, i.uuid FROM calls_invites i
               JOIN calls_invite_states s USING (uuid)
               WHERE i.status = 'ringing' AND s.status = 'missed' ORDER BY i.ring_until LIMIT 128"""
        ).fetchall()
    for row in pending:
        with contexts.Context().session_manager() as session:
            _lock(session, row["meet_uuid"])
            if session.execute(
                """SELECT 1 FROM calls_invites i JOIN calls_invite_states s USING (uuid)
                   WHERE i.uuid = %s AND i.status = 'ringing' AND s.status = 'missed'""",
                (row["uuid"],),
            ).fetchone():
                _update_invite(session, row["uuid"], "missed")
