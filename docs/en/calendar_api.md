# Workspace Calendar API

Each user has a default **Личный календарь** in each project. Its
`primary` flag is true. It cannot be renamed or removed. Migration 0332
preserves existing meetings and moves preview shared events into each
organizer's personal calendar. The first list request also provisions the
default for a new user.

Use `GET /api/workspace/v1/calendar/participants/` to restrict the user picker
to eligible project members. Each item contains a user `uuid`. Resolve names
through the Workspace directory and skip the organizer. Standard Restalchemy
filters and pagination apply. Membership is checked again when saving.

Only the organizer and the users in `participant_uuids` see the meeting.
The array takes unique active project user UUIDs. With no invitees the
meeting is private. Each invitation appears in the participant's default
calendar even before their first visit. Everyone sees the same event UUID,
with their own `calendar_uuid` for reads, filters and live updates. Moving
the original meeting changes only the organizer's calendar. Removing someone
revokes direct and list access and hides prior content during event replay.

The organizer can set `participants_can_edit` (JSON boolean, default false).
When enabled, participants may update `payload` and delete the meeting for
everyone. Only the organizer can change membership, set this permission
or move the event. PUT requires the event payload. Omitting either access
field preserves its value. Use `participant_uuids: []` to remove all invitees.

Example POST body for a meeting editable by one participant

```json
{
  "calendar_uuid": "47759007-4327-44a8-a9f6-3582da7f1261",
  "participant_uuids": ["503ce6bf-8456-433c-a1e8-573b8ad24e64"],
  "participants_can_edit": true,
  "payload": {
    "kind": "event",
    "title": "Project meeting",
    "starts_at": "2026-12-25T09:00:00Z",
    "ends_at": "2026-12-25T10:00:00Z",
    "location": "https://workspace.example/public/calls/links/8631d388-90c3-45fa-b5a3-399a5fe94a65"
  }
}
```

A Workspace video meeting uses the existing `payload.location` field. Create a
member link with `POST /api/workspace/v1/calls/links/` and `{"allow_guests": false}`
or paste an existing link. Store the full URL ending in
`/public/calls/links/{link_uuid}`. Saving the event does not ring participants
or start a call.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`, `POST` | `/api/workspace/v1/calendar/calendars/` | List or create calendars. |
| `GET`, `PUT`, `DELETE` | `/api/workspace/v1/calendar/calendars/{calendar_uuid}` | Read, rename or remove an empty calendar. |
| `GET`, `POST` | `/api/workspace/v1/calendar/events/` | List or create events. |
| `GET`, `PUT`, `DELETE` | `/api/workspace/v1/calendar/events/{event_uuid}` | Read, edit or delete an event. |
| `POST` | `/api/workspace/v1/calendar/events/{event_uuid}/actions/move/invoke` | Move your event between writable calendars. |

An event's `payload` has `kind: event`, a `title`, optional `description` and
`location`, and required `starts_at` and `ends_at`. Both times use UTC with
a `Z` suffix. The client handles display time zones and all-day presentation.
For events that overlap a time window, send `starts_before` with the window end
and `ends_after` with its start. Both bounds are exclusive. The collection also
supports the normal pagination and `calendar_uuid` filter.

Events and calendars use the shared Workspace cursor and `calendar.event.*` and
`calendar.calendar.*` realtime kinds.

## Internal calendars

Create a personal calendar with a name and an optional UUID. Workspace rejects external
account links. Calendar and event routes return only internal resources,
including when a client supplies a UUID or a date range.

Stop older workers before upgrading and back up the database. Migration 0321
hides external calendars and their events. Migration 0322 permanently deletes
Workspace calendars linked to a CalDAV account or carrying a CalDAV binding,
including bindings left after account removal. Their events and remote bindings
are deleted by cascade. A downgrade cannot restore them.

Internal calendars, other providers' data, accounts and encrypted credentials
are preserved. The worker no longer reads calendar credentials or contacts
calendar servers. The migration leaves remote calendars untouched.

The change feed filters snapshots before pagination and keeps existing cursor
positions. For changes recorded before the upgrade, replay requires a matching
internal calendar that already existed when the change was recorded. If the
calendar was deleted and its origin cannot be verified, replay skips that old
snapshot. New internal changes retain their origin even after calendar deletion.
