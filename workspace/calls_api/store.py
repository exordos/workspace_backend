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
            "SELECT 1 FROM calls_active_meets WHERE uuid = %s AND topic_uuid IS NOT NULL",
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


def join(session: typing.Any, meet: models.Meet, device: uuid.UUID) -> uuid.UUID:
    # Retire the row transactionally. A refusal rolls it back, so postpone the
    # irreversible media disconnect until the replacement has been admitted.
    previous = _take_grant(session, meet, device)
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
    inserted = session.execute(
        """
        INSERT INTO calls_connections
            (meet_uuid, user_uuid, device_uuid, generation, membership_uuid, membership_generation)
        SELECT meet_uuid, user_uuid, %s, %s, membership_uuid, membership_generation
        FROM calls_memberships WHERE meet_uuid = %s AND user_uuid = %s
        RETURNING generation
        """,
        (device, generation, meet.uuid, meet.user_uuid),
    ).fetchone()
    if not inserted:
        raise exceptions.NotFoundError(path=str(meet.uuid))
    session.execute(
        "UPDATE calls_meets SET last_grant_at = statement_timestamp() WHERE uuid = %s",
        (meet.uuid,),
    )
    if previous:
        media.disconnect(meet.uuid, _identity(previous))
        _empty_if_last(session, meet.uuid)
    return generation


def _take_grant(
    session: typing.Any, meet: models.Meet, device: uuid.UUID
) -> dict | None:
    if not _lock(session, meet.uuid):
        raise exceptions.NotFoundError(path=str(meet.uuid))
    return session.execute(
        """DELETE FROM calls_connections
           WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s
           RETURNING user_uuid, device_uuid, generation, membership_uuid""",
        (meet.uuid, meet.user_uuid, device),
    ).fetchone()


def leave(
    session: typing.Any, meet: models.Meet, device: uuid.UUID, match: str
) -> None:
    previous = _take_grant(session, meet, device)
    if previous:
        if match != f'"{previous["generation"]}"':
            raise models.ReplacedGrant()
        media.disconnect(meet.uuid, _identity(previous))
        _empty_if_last(session, meet.uuid)


def _permitted(
    session: typing.Any, meet_uuid: uuid.UUID, identity: str, *, require_active: bool
) -> bool:
    parts = identity.split(":")
    if len(parts) != 3:
        return False
    user, device, generation = map(uuid.UUID, parts)
    return (
        session.execute(
            """
            SELECT 1 FROM calls_permitted_grants
            WHERE meet_uuid = %s AND user_uuid = %s AND device_uuid = %s AND generation = %s
              AND (NOT %s OR EXISTS (SELECT FROM calls_active_meets WHERE uuid = meet_uuid))
            """,
            (meet_uuid, user, device, generation, require_active),
        ).fetchone()
        is not None
    )


def admitted(session: typing.Any, claims: dict) -> bool:
    video = claims["video"]
    return bool(video.get("roomJoin")) and _permitted(
        session, uuid.UUID(video["room"]), claims["sub"], require_active=True
    )


def _check_deadline(session: typing.Any, room: uuid.UUID, identity: str) -> None:
    """Under the meet lock, accept only an existing, timely media connection."""
    key = (room, *map(uuid.UUID, identity.split(":")))
    participant = media.participant_info(room, identity)
    if participant:
        joined = int(participant.get("joined_at_ms") or 0)
        if (
            joined > 0
            and session.execute(
                """SELECT 1 FROM calls_meets WHERE uuid = %s
               AND to_timestamp(%s / 1000.0) < empty_since + interval '60 seconds'""",
                (room, joined),
            ).fetchone()
        ):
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


def _identity(row: dict) -> str:
    identity = f"{row['user_uuid']}:{row['device_uuid']}"
    return f"{identity}:{row['generation']}" if row["membership_uuid"] else identity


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
    if not active or len(identity.split(":")) != 3:
        return
    key = (meet_uuid, *map(uuid.UUID, identity.split(":")))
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
