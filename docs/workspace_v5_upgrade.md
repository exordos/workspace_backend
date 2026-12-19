# Retiring chat synchronization

Migration 0320 converts existing chats in place. Deploy the corresponding
Messenger API, workers and UI in the same maintenance window. Clients must
use Workspace UUIDs. Chat resources no longer expose source, provider or
synchronization fields. Direct conversations, membership permissions and
encryption still apply.

Android 1.4.8 sends `"source_name": "native"` when it creates a stream.
For older clients, `POST /api/workspace/v1/messenger/streams/` temporarily
accepts and discards this exact value before model validation. It is never
stored or returned. New clients should omit the field. Remove this exception
once clients that send it have been retired.

## Release order

Build and stage the backend and client versions together. Rehearse the full
upgrade with a restored database and its matching attachment store in isolation.
Verify access as both an original recipient and a user outside the original
audience. Include an upgrade of an installed desktop client in the rehearsal.

### Before the update

1. Finish any required history import on the old installation. Resolve pending
   attachments and outbound writes and stop accepting new writes on both sides.
   The migration preserves messages already stored in Workspace. It does not
   fetch remote-only messages, copy remote files or deliver pending operations.
2. Stop the old synchronization workers and any separate bridge instance.
   Keep the old binaries stopped throughout the update. Bootstrap waits for
   existing writers to exit before applying migrations.
3. Back up PostgreSQL and the attachment store together. Check the restore
   procedure and record a sample of message, stream, topic and attachment UUIDs
   from private and shared conversations. Record the visible recipients, flags,
   timestamps, author and content of those messages for comparison.

### During the maintenance window

1. Keep user traffic closed. Upgrade the backend first. Run the normal bootstrap
   and verify migration 0320 has completed before bringing up the new API,
   Messenger worker and event service. Stop the rollout if an old writer
   is still running or if the migration fails.
2. Check API readiness, background processing and event delivery. Keep the
   retired synchronization services disabled. Let the counter worker drain
   the migration queue before switching the web UI. Refresh the browser
   session and catalog. Verify that a muted topic is still muted.
3. Check retained chats and files, direct chat reopening and a send followed
   by a reload. Test an encrypted chat, Mail and Calendar. Check that the
   upgraded desktop client can open the same history and send without bridge
   calls. Verify client reconnection after the event cursor change.
4. Reopen traffic after verification. Publish the matching desktop update
   against the migrated backend. Monitor failed requests, delivery queues
   and authorization errors. Keep the coordinated backup for recovery.

## What changes

The migration keeps canonical messages, content revisions, placements,
reactions, polls, per-user flags and existing membership rows. It retains
previously restricted history and the topic scope for direct file access.
A former imported profile keeps its UUID and becomes a local profile. No IAM
account is created. Topic notification settings stay unchanged.
For imported topics, `mute` now counts all unread messages as passive and
`unmute` counts only direct mentions as active. The recount itself does
not request push notifications.

Shared topic summaries cannot include messages with a restricted audience.
The migration invalidates existing summaries, in-flight claims and queued
summary text in affected topics. Future summaries use only shared messages.
Reopening a direct chat restores only the requesting participant. If needed,
Workspace selects a shared default topic or creates one without widening
access to restricted history.

The old triggers, views, routing metadata and chat accounts are removed from
the active schema. Other account providers remain available. On installations
with bridge data, detached tables in the private `workspace_import_archive`
schema are for offline recovery only. They are outside the application search
path. Restrict archive access and include it in backup and retention planning.
The archive does not support restarting synchronization.

## Verification and recovery

After the update clients must refresh their catalogs and event cursors.
Compare the same UUIDs and recipients, including a user who should have no
access. Check attachment downloads, a new message in an existing topic,
message edits and counters. Verify that only the current workers are running.

This migration is forward-only. To roll back, stop the new services, restore
the coordinated backup and redeploy the previous application versions.
Any writes since the backup must be reconciled before restoring.
