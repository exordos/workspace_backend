# Workspace Calendar API

Calendar resources belong to the active IAM project and current user. The API
supports personal one-time events.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`, `POST` | `/api/workspace/v1/calendar/calendars/` | List or create calendars. |
| `GET`, `PUT`, `DELETE` | `/api/workspace/v1/calendar/calendars/{calendar_uuid}` | Read, rename or remove an empty calendar. |
| `GET`, `POST` | `/api/workspace/v1/calendar/events/` | List or create events. |
| `GET`, `PUT`, `DELETE` | `/api/workspace/v1/calendar/events/{event_uuid}` | Read, edit or delete an event. |
| `POST` | `/api/workspace/v1/calendar/events/{event_uuid}/actions/move/invoke` | Move to another owned calendar. |

An event's `payload` has `kind: event`, a `title`, optional `description` and
`location`, and required `starts_at` and `ends_at`. Both times use UTC with
a `Z` suffix. The client handles display time zones and all-day presentation.
For events that overlap a time window, send `starts_before` with the window end
and `ends_after` with its start. Both bounds are exclusive. The collection also
supports the normal pagination and `calendar_uuid` filter.

Events and calendars use the shared Workspace cursor and `calendar.event.*` and
`calendar.calendar.*` realtime kinds.

## Internal calendars

Create a calendar with a name and an optional UUID. Workspace rejects external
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
