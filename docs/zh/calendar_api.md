# Workspace Calendar API

Calendar resources belong to the active IAM project and current user. The API
supports one-time events and recurring series in personal or CalDAV calendars.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`, `POST` | `/api/workspace/v1/calendar/calendars/` | List or create calendars. |
| `GET`, `PUT`, `DELETE` | `/api/workspace/v1/calendar/calendars/{calendar_uuid}` | Read, rename or remove an empty calendar. |
| `GET`, `POST` | `/api/workspace/v1/calendar/events/` | List or create events. |
| `GET`, `PUT`, `DELETE` | `/api/workspace/v1/calendar/events/{event_uuid}` | Read, edit or delete an event. |
| `POST` | `/api/workspace/v1/calendar/events/{event_uuid}/actions/move/invoke` | Move to another owned calendar. |

An event's `payload` has `kind: event`, a `title`, optional `description` and
`location`, and required `starts_at` and `ends_at`. Both times use UTC with
a `Z` suffix. An optional IANA `time_zone` sets the local time of a recurring event.
Use `all_day: true` for dates, with both bounds at local midnight and an
exclusive end. When editing an all-day event, omitting `all_day` keeps its
date semantics. Send `all_day: false` to change it to a timed event.
CalDAV receives ordinary iCalendar DATE values. When the client chooses a zone
that differs from the collection's zone, Workspace records it on the event in
`X-EXORDOS-ALL-DAY-TZID`. An event without this property uses the collection zone.
For events that overlap a time window, send `starts_before` with the window end
and `ends_after` with its start. Both bounds are exclusive. The collection also
supports the normal pagination and `calendar_uuid` filter.

Events and calendars use the shared Workspace cursor and `calendar.event.*` and
`calendar.calendar.*` realtime kinds.

## Recurring events

Create a series through the same collection as a one-time event. For example:

```json
{
  "calendar_uuid": "6e9104e6-97dc-49a4-8204-a628b3e7731a",
  "payload": {
    "kind": "event",
    "title": "Weekly planning",
    "starts_at": "2026-03-23T08:00:00Z",
    "ends_at": "2026-03-23T09:00:00Z",
    "time_zone": "Europe/Berlin",
    "recurrence_rule": "FREQ=WEEKLY;BYDAY=MO;COUNT=8"
  }
}
```

The create response identifies the series. Lists and realtime events contain
individual occurrences within 365 days either side of now. For each one,
`series_uuid` identifies the series and `recurrence_id` identifies its original
start. Workspace derives the occurrence UUID from a private per-calendar seed. The
UUIDv8 subtype with the two-byte prefix `WS` is reserved for occurrences. Moving the occurrence or syncing it back after it leaves the
window preserves its UUID and recurrence ID.
A calendar with no external account rotates the window using the Workspace worker.

To edit or delete one occurrence, use its UUID. To edit or delete the entire
series, use its `series_uuid`. Read the chosen resource and send its exact
`updated_at` value in double quotes as the `If-Match` header on `PUT` or
`DELETE`. A stale or missing revision returns HTTP 412. After a conflict,
refresh the event and reapply the user's edits. The event PUT accepts a full
payload. A series edit keeps existing exceptions. An occurrence edit changes
only that occurrence. A successful move outside the rolling window returns
the edited occurrence. The override stays in the series, and the occurrence
becomes readable again when its new dates enter the window. Deleting an
occurrence records a cancellation.

Workspace supports daily, weekly, monthly and yearly rules, plus CalDAV
additional dates, excluded dates and individual overrides. Each series can
project up to 2,000 occurrences with a combined limit of 8 MiB of serialized
occurrence payloads in the window. A recurring iCalendar resource, including
its overrides and provider properties, can occupy up to 1 MiB. An occurrence
can span up to 366 days. Workspace skips elapsed intervals arithmetically for
plain daily and weekly series in UTC, floating time or civil dates. If more
than 36,525 intervals precede the window, rules with filters, additional
dates, exceptions or a named time zone exceed the supported history.
Legacy EXRULE, subdaily rules and rules with
multiple values for BYHOUR, BYMINUTE or BYSECOND are unsupported. If a
provider resource cannot be imported, the account's `error_description`
reports the count and other resources continue synchronizing.

## External Accounts

Use `/api/workspace/v1/external_accounts/` for accounts linked to Mail, Calendar
or Messenger. `/api/workspace/v1/messenger/external_accounts/` is an alias.
The read-only `capabilities` array describes which sections can reference the
account. Connection and delivery status are separate from capabilities.

Create a CalDAV account by sending the following JSON to the external-accounts
collection. A user can connect several accounts in one Workspace project. The
worker discovers every calendar that supports events for each account.

```json
{
  "provider": "caldav",
  "settings": {
    "url": "https://calendar.example.org/remote.php/dav/",
    "username": "customer",
    "password": "application-password"
  }
}
```

Use the server's HTTPS CalDAV address. Redirects can stay on that HTTPS origin.
If the host redirects to a different origin, use the final CalDAV address.
For servers on private networks, have the Backend operator
[configure the CalDAV endpoint](mail_api.md#private-groupware-endpoints).
Workspace stores the password encrypted and omits it from responses and events.
The synchronization worker changes `status` to `active` when discovery and the
first pull succeed. The worker imports provider edits, cancellations and
deletions on each successful poll.

Creating, editing or deleting an event in a writable CalDAV calendar writes
through to the provider. Updates and deletes check the provider ETag before
changing the resource. The calendar's name can also be updated where the
provider grants permission. Creating or deleting a provider calendar,
moving a series to another calendar and editing invitations are outside these
operations. Workspace manages calendars created without an external account
locally, including their recurring series.

For safe retries after an uncertain create result, supply a client-generated
event `uuid` on `POST /v1/calendar/events/` and reuse it with the same calendar
and payload. CalDAV creation uses that UUID to identify the remote event and
recover the same resource on retry.

To disconnect, send `{"disabled": true}` to the account's update route. This
removes the stored password and stops the next sync. Imported resources stay
linked to the disabled account. Accounts with imported resources can be
disconnected through this update, which preserves their links. To reconnect,
update `disabled` to `false` and
include a new `settings.password`. To use a different endpoint or login, create
another account.


## Downgrading

An older backend can only represent a one-time event. Before rolling back
the series migration, export and remove any Workspace-managed series. The
migration stops if a local series would be lost and restores the one-time
event payload format for the older backend. It removes the local copies of
CalDAV series and their bindings. The original series stay on the provider.
