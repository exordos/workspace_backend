# Native Workspace calls

Workspace uses RestAlchemy for call discovery, creation and device access.
LiveKit carries microphone, camera and screen video over WebRTC. Both members
and admitted guests can publish these three sources in their meeting. Screen
audio, data publishing and recording are not granted. The camera and screen
start off. Each screen share requires a new user selection. Deploy the backend
before enabling screen sharing in clients. Existing participants must rejoin
for new media permissions to apply.

Connected clients receive incoming calls over Workspace events. Only owners of reusable links can end a meeting for everyone.

## Public API

Use the current Workspace project and bearer token. Unless otherwise specified, paths below start
at `/api/workspace/v1/calls`. Meet discovery returns active calls in readable
topics. Invited project users outside a stream use the invitation collection.
Unregistered guests use only the link flow below.

| Method | Path | Successful result |
| --- | --- | --- |
| GET | `/meets/` | 200, array of active meets |
| POST | `/meets/` | 201, created meet and Location header |
| GET | `/meets/{uuid}` | 200, one meet |
| POST | `/meets/{uuid}/actions/join/invoke` | 200, short-lived room credentials and `ETag` |
| POST | `/meets/{uuid}/actions/leave/invoke` | Send `If-Match` from join. 204, empty body |
| GET | `/invites/` | 200, visible invitations |
| GET | `/invites/{uuid}` | 200, one invitation |
| POST | `/invites/` | 201, created invitation and Location header |
| POST | `/invites/{uuid}/actions/decline/invoke` | Invitee declines. Send `{}` for 204 |
| POST | `/invites/{uuid}/actions/cancel/invoke` | Inviter cancels. Send `{}` for 204 |

The complete request and response schemas are in [OpenAPI](public_workspace_api.yaml).
Use the standard optional RestAlchemy filters and pagination. For example,
`GET /meets/?topic_uuid=03000000-0000-4000-8000-000000000003&page_limit=1`
returns an empty array when the topic has no active call. Pass the
`X-Pagination-Marker` header value as `page_marker` for the next page.

### Reusable links

Share the browser URL `https://<server>/public/calls/links/<link_uuid>`.
A link belongs to its creator in a single project. It can exist before a meeting starts and
survives the end of each meeting. If a join webhook is delayed past the empty-room deadline, the server checks the current media roster before starting a new meeting. A timely connection keeps the existing meeting alive. A failed roster check returns 503 so the client can retry. There is no topic, call card or ringing
invitation. Never put access tokens in the URL. Treat guest-enabled URLs as
private invitations. Exclude requests with `/calls/links/` in their path or
Referer from proxy and analytics logs at every TLS edge. Verify with a disposable
link before enabling guests. The application and packaged nginx skip these
access records. The proxy also checks the normalized path and conservatively
omits raw access records containing a percent escape in the URL or Referer.
Since nginx includes the Referer in raw upstream errors,
the Workspace virtual host records HTTP failures with only the method,
status, upstream status and duration. Apply both protections at external
TLS proxies, including when the destination is not a call endpoint.

Paths in this table start at `/api/workspace/v1`. Only the `/public/`
actions support guests without an IAM session. Guest access still requires
an enabled link and a valid guest admission for leave. Topic calls and link
management remain under authenticated `/calls/` routes.

| Method | Path | Successful result |
| --- | --- | --- |
| POST | `/calls/links/` | 201 and a server-generated link. Send `{}` for members only or `{"allow_guests":true}`. |
| GET | `/calls/links/` | 200, the caller's non-revoked links with normal filters and pagination |
| GET | `/calls/links/{link_uuid}` | 200, one link owned by the caller |
| GET | `/public/calls/links/{link_uuid}/actions/preview/invoke` | 200, `allow_guests` and an optional `project_id` for authenticated project members. No meeting changes. |
| POST | `/public/calls/links/{link_uuid}/actions/join/invoke` | 200, current meeting and a device grant |
| POST | `/public/calls/meets/{meet_uuid}/actions/leave/invoke` | 204, leave one device with the join `ETag` and `device_uuid` |
| POST | `/calls/meets/{meet_uuid}/actions/end/invoke` | Owner sends `{}`. 204 ends just this meeting. |
| DELETE | `/calls/links/{link_uuid}` | 204, revoke this link as its owner |

A signed-in visitor first calls preview with their current bearer on the link
server. If the visitor belongs to the target project, preview includes its UUID
even when another project is selected. Anonymous visitors and non-members only
receive `allow_guests`. Use the session for the same user and target project
for join, leave and end. A bearer for another project still gets 404 on join.

The first join locks the link and creates one meeting. Concurrent joins use
the same meeting. A project member sends their bearer token and a body such as
`{"device_uuid":"06000000-0000-4000-8000-000000000006","join_order":2}`.
The server supplies their display name.

For member re-entry, allocate an increasing integer (1 to 9007199254740991)
before each join, shared across tabs on the same device. If a browser times
out, its request can still reach the server after a newer join. An active
ordered grant for that meeting, member and device can only be replaced by
a greater `join_order`. Older, duplicate or missing values return 412 and
leave that connection intact. Clients omitting the optional field retain
arrival ordering when the active grant has no order. Guests omit the field.

Guest entry is opt-in. An unregistered visitor omits
Authorization and sends the following after choosing to join.

```json
{
  "device_uuid": "07000000-0000-4000-8000-000000000007",
  "name": "Alex"
}
```

Guest names must have 1–64 characters after trimming. The server rejects
control and formatting characters. Join returns `meet_uuid`, `rtc_url`,
`access_token`, `identity` and `can_end` with `Cache-Control: no-store` and
a quoted `ETag`. Identity starts with `guest:` or `member:` and contains a
unique admission ID. The media client uses `access_token` only with LiveKit.

Guest joins also return a fresh opaque `guest_token`. Keep it only in memory
for that connection. For public leave send `Authorization: Bearer <guest_token>`,
the original quoted `ETag` in `If-Match` and the same `device_uuid` in the body.
This bearer grants no other access. A reload or another tab gets a new
admission, even if it supplies the same device UUID. A late leave can only
release its original admission. Repeating leave after a departure webhook
is safe. No IAM account is created. Link access grants no chat or directory access.

Leave sends `If-Match` with the admission tag. A superseded tag returns 412.
A confirmed return within 60 seconds of the last departure continues the
meeting. After the timeout or an explicit end, the next join starts a fresh
meeting under the same link. A late end cannot affect the new meeting.
Revocation returns 404 on subsequent entry. The attendance worker disconnects
guests, while connected project members can stay. The server permits up to 32
guest grants and 60 guest join requests per minute per link, subject to the
usual account and project limits. Limit errors return 429.

### Start a topic call

Generate the meet UUID once for the creation attempt. Send this body to
`POST /meets/`.

```json
{
  "uuid": "01000000-0000-4000-8000-000000000001",
  "topic_uuid": "03000000-0000-4000-8000-000000000003"
}
```

Creation and subsequent reads return the same fields.

```json
{
  "uuid": "01000000-0000-4000-8000-000000000001",
  "topic_uuid": "03000000-0000-4000-8000-000000000003",
  "project_id": "09000000-0000-4000-8000-000000000009",
  "created_at": "2026-12-20T10:00:00.125000Z",
  "updated_at": "2026-12-20T10:00:00.125000Z"
}
```

Each new UUID creates an independent call, even when the topic already
has active calls. Reusing an existing UUID produces 409. After a lost
response, look up the exact UUID and check the topic before joining.
A successful creation in an ordinary
topic publishes one message from the initiator in the same transaction.
Creation is disabled by default (503). Enable it only after the reader
upgrade described below. Existing meets remain readable while creation
is disabled.
Clients that support cards send `X-Workspace-Call-Cards: 1` on message
and event requests. For WebSocket, offer `workspace.events.v1.calls`
and the original `workspace.events.v1` alongside the bearer subprotocol.
Preserve the header and the negotiated subprotocol at the gateway.
Legacy readers see a Markdown placeholder (`📹 Workspace call`) under the
same message UUID. This keeps older clients able to read the full history
and event stream. With the opt-in, the message and the standard
`message.created` event carry this payload.

```json
{
  "kind": "call",
  "meet_uuid": "01000000-0000-4000-8000-000000000001"
}
```

Only the server can create that payload. Clients cannot edit the card or
send it through Messenger. Joining produces no additional message.
Encrypted topics use call discovery in the header without a plaintext card.
The media server terminates WebRTC transport encryption. Chat encryption does
not extend to media.

### Invite project users

Once LiveKit confirms the caller's presence, a member who can read the topic
can invite a project user, including someone outside the stream. Send one
`POST /invites/` per person. Generate a fresh UUID for each new attempt.

```json
{
  "uuid": "04000000-0000-4000-8000-000000000004",
  "meet_uuid": "01000000-0000-4000-8000-000000000001",
  "invitee_uuid": "05000000-0000-4000-8000-000000000005"
}
```

The server takes the project and inviter from the current identity. The
201 response and subsequent GET use the same schema.

```json
{
  "uuid": "04000000-0000-4000-8000-000000000004",
  "meet_uuid": "01000000-0000-4000-8000-000000000001",
  "invitee_uuid": "05000000-0000-4000-8000-000000000005",
  "inviter_uuid": "06000000-0000-4000-8000-000000000006",
  "project_id": "09000000-0000-4000-8000-000000000009",
  "status": "ringing",
  "ring_until": "2026-12-20T10:01:30.000000Z",
  "can_join": true,
  "created_at": "2026-12-20T10:01:00.000000Z",
  "updated_at": "2026-12-20T10:01:00.000000Z"
}
```

Invitations create no chat messages or unread counts. The inviter and invitee
receive `object_type=call_invite` on the existing events stream. The payload
contains every field above plus `kind=call_invite.created` or
`kind=call_invite.updated`. Ring on the invitee's devices only, while the
status is `ringing` and the UTC deadline is in the future. Reconcile against
the collection on reconnect. An event snapshot may predate the end of the
meeting. WebSocket delivery requires a running client. This version does
not wake a terminated mobile app through APNs or FCM.

The inviter and invitee can both read the history. Other connected topic
members can list only current rings for their meetings. Example queries follow.

```http
GET /api/workspace/v1/calls/invites/?meet_uuid=01000000-0000-4000-8000-000000000001&status=ringing
GET /api/workspace/v1/calls/invites/?invitee_uuid=05000000-0000-4000-8000-000000000005&status=missed&page_limit=20
```

A new attempt cancels the previous ringing attempt for this meeting and
recipient. Earlier missed calls remain usable. A duplicate UUID or an already
connected recipient yields 409. Five attempts per inviter, recipient and
project are allowed in a rolling minute. The sixth yields 429.

### Answer on one or more devices

Send `POST /meets/01000000-0000-4000-8000-000000000001/actions/join/invoke`.

```json
{
  "device_uuid": "02000000-0000-4000-8000-000000000002",
  "invite_uuid": "04000000-0000-4000-8000-000000000004"
}
```

A successful admission marks the invitation `accepted` and stops ringing on
the user's other devices. Each device can still join with its own `device_uuid`
and the same `invite_uuid`. Failed admission rolls back the status change.
An unanswered invitation becomes `missed` after 30 seconds. A ringing, missed
or accepted invitation allows entry while `can_join` is true. Declining or
cancelling is possible only while ringing. A conflicting action returns 409.

The server checks the authenticated recipient, project and exact meet.
An invitation does not grant stream membership, access to messages or access
to the Meet resource. Hidden resources return 404. Removing a member
invalidates earlier invitations and active grants, including those issued
before the user became a member. Re-adding the user does not restore an old
invitation. A participant can send a new one. The server checks guest
admission against the project user, invite and meeting on media access.
Pending invitations do not keep an empty meeting alive.

### Join and leave

For an ordinary join from a topic and for every leave, send only the existing
Workspace device ID.

```json
{"device_uuid":"02000000-0000-4000-8000-000000000002"}
```

A join response includes `Cache-Control: no-store` and a strong `ETag` for
this admission. Keep the tag in memory with the room. When leaving, echo it
unchanged in `If-Match`, including the quotes. For example, a join with
`ETag: "02000000-0000-4000-8000-000000000003"` requires
`If-Match: "02000000-0000-4000-8000-000000000003"`. A missing header yields
428. A stale tag yields 412 and leaves a replacement connection intact.
Pass the credentials
directly to the LiveKit client. Keep them out of messages, logs and storage.

```json
{"rtc_url":"wss://rtc.example.org","access_token":"[REDACTED]"}
```

Device IDs are scoped to the authenticated user in the project. Each user
can have up to eight current device grants per meet. Across all meets in
one project, the default limits in `[calls]` are `user_grant_limit = 32`
per user and `project_grant_limit = 256` overall. These count pending and
connected devices. The separate `project_room_limit = 256` counts rooms
that have issued a grant and are occupied or recently vacated. Retain the
slot until both 60 seconds after the last departure and 120 seconds after
the last grant. This covers delayed handshakes and the LiveKit room timeout.
A join over budget gets 429. Rejoining on an existing
device reuses its slot. Creating calls has no per-topic limit. An unused
admission expires once the worker confirms absence after 60 seconds.
Rejoining on that device replaces its connection and invalidates the old
grant. Leave affects only that device. The client should release local media
even if the HTTP request fails. An invalid body yields 400 and an unavailable or hidden meet yields
404. Missing media configuration or an unsuccessful required disconnection
can yield 503.

The server gives each grant a distinct media identity. It rechecks admission
on the signed join event and disconnects a late arrival after leave or
replacement. Conflicting connection IDs and departure events are checked
against the current participant before retiring a grant. Once per second
under normal load, an independent process checks grants against topic
visibility and the original membership, interleaving revocations across
projects. A separate process lists rooms and participants on the dedicated
LiveKit server. A scan must start after the unused grant deadline to
expire an unused grant in an active room. A missing join event is
recovered from the participant identity and SID. When a
confirmed participant is absent across successful checks for five seconds,
the worker accounts for the departure. Failed roster requests do not count
as evidence that a room is empty. The worker removes
participants without a matching grant even if a join event was lost or a
previous removal failed. Removing a member revokes their devices even if they are
added back. Deleting the topic retires the meet UUID permanently. The worker
retries unsuccessful removals. Media disconnection is asynchronous and can
be delayed if the control service is unavailable.

A new meet has 60 seconds to receive its first confirmed media connection.
Issuing a grant alone does not count as attendance. Once connected, any
remaining device keeps the meet active. The last departure starts the
60-second empty interval. A confirmed reconnection cancels that interval.
At the deadline the server excludes the meet from reads and rejects new
joins. If a roster scan or signed event crosses that deadline, the server
checks the current participant under the meet lock. Only an authorized
connection that LiveKit confirms joined before the deadline can restore
the meet. A failed lookup is retried. Membership revocation runs independently.
The original card remains in the topic as an ended call.

## Deployment

1. Apply Workspace migrations to HEAD, including `0323` for calls, `0324` for
   parallel calls in one topic, `0325` for grant revocation, `0326` for
   invitations, `0327` for guests who later join a stream and `0328`–`0329` for
   reusable links and ordered member admission. Drain link grants before
   rolling back the link migrations. Drain calls
   on earlier preview builds before upgrading. The new worker revokes legacy
   grants. Rolling back `0325` is blocked once a deleted topic has left a
   reserved room UUID or different users share a device ID. Preserve `ETag`
   and `If-Match` at the gateway. For media-enabled builds, place
   the upstream `livekit_1.14.1_linux_amd64.tar.gz` archive under
   `exordos/images/`. The install script checks its pinned SHA-256 digest.
   Obtain it before building the backend element.

   ```sh
   gh release download v1.14.1 --repo livekit/livekit \
     --pattern livekit_1.14.1_linux_amd64.tar.gz --dir exordos/images
   ```

2. Deploy all readers first. Leave `[calls] allow_creation = false`
   (default) while upgrading every API process, event service and background
   message consumer. Verify that every instance can decode the `call` kind.
   The previous server rejects it even for legacy clients. Once any card
   has been written, keep compatible readers in service if rolling back.
   Turning creation off prevents new cards but leaves existing cards intact.
   Build the Workspace element with both `--manifest-var calls_rtc_url=wss://rtc.example.org`
   and `--manifest-var calls_node_ip=<reachable-media-IP>`. These are deployment
   inputs. The manifest provisions the signing key and the systemd service.
   Without media configuration, creation returns 503.
3. Route `/rtc` and its subpaths at the TLS edge to the backend nginx
   WebSocket location. Preserve the query, Authorization and Upgrade
   headers. The gateway uses the browser's `access_token` parameter when
   present and otherwise uses the SDK's Authorization header. Both the
   admission check and LiveKit receive the selected credential. Disable
   credential and query logging. Keep the authorization subrequest, webhooks, and the media
   control port 57882 private. The media image installs an nftables output
   rule before starting LiveKit. Only the nginx worker (`www-data`) and API
   (`workspace`) accounts can connect to the loopback listener on TCP 57882.
   Keep the `livekit.nft` include when replacing the host firewall policy.
   The managed S3 deployment sets `[workspace_api] worker_user = workspace`
   for the private listener. Configuring an RTC URL alone preserves the
   original HTTP worker UID (`nobody` by default). For local storage keep
   that UID when using an external media service. Before switching to the
   dedicated local listener, migrate ownership of the configured local file
   and sticker directories, including private objects and metadata, to
   `workspace` during a maintenance window. Verify existing downloads and
   new uploads as the target user before setting `worker_user`. Keep file
   modes private. Check the effective worker UID and verify leave returns
   204 after deployment. A successful browser handshake alone exercises only
   the nginx path to LiveKit.
   Forward UDP 57885 and TCP 57881 to the media
   node using the advertised IP. Verify both media directions from the
   intended client network. This installation has no TURN relay.
4. After confirming the reader rollout and gateway configuration, enable
   creation with `--manifest-var calls_allow_creation=true`. Verify a
   two-device call, camera and microphone changes, individual
   leave, membership removal and expiry after the last disconnect. Monitor
   signed participant events and the reconciliation worker. Losing both
   event delivery and room inventory delays recovery.

5. Keep `[calls] allow_links = false` (the default) during a rolling upgrade,
   even when topic calls already have `allow_creation = true`. Older attendance
   workers treat link identities as unknown and disconnect them. Replace and
   drain **all** old API, webhook and attendance workers for the media service.
   Verify the invitation logging policy through each proxy, including encoded
   requests and referrers. Then enable `--manifest-var calls_allow_links=true`
   alongside `calls_allow_creation=true` on all instances before deploying the UI.
   With links off, creation and member or guest joins return 503, and new link
   handshakes fail. Existing participants can still leave. Before rollback,
   disable links, end or drain linked meetings and verify that no link grants
   remain before starting an older worker.

## Check calls from the gateway machine

When a client runs on the host that owns the advertised IPv4 address, its
packets originate locally. A DNAT rule in `PREROUTING` only handles traffic
arriving from another machine. Route local connections to the same media
node as well. If the gateway uses iptables, scope the `nat OUTPUT` rules to
that source and destination IP and just the two media ports. Keep the
existing rules for remote clients.

Run these checks on the host that owns the address.

```sh
WORKSPACE_CALLS_NODE_IP="$advertised_ip" python -m pytest -q workspace/tests/deployment/test_calls_host_media.py
```

An accepted TCP connection and no UDP rejection only establish basic
reachability. Start a call from a different machine and join from the
gateway. Verify increasing inbound audio samples and decoded video frames
at both endpoints. A successful `join` response and a WebSocket handshake
alone do not establish media connectivity.
