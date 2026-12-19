# Immutable message contents

Message identity, placement, read state and timestamps remain
on their existing records. `messenger_messages.content_uuid` points to a shared
`messenger_message_contents` page containing the entire typed Workspace payload
and optional historical raw Markdown. New messages have no second representation.
The resolver distinguishes a missing representation from an empty one.

Both representations have generated SHA-256 hashes. The pair of hashes is unique;
the resolver also compares the exact payload and provider bytes before reusing a
page. Concurrent inserts converge without updating an existing page. A database
trigger rejects page updates.

An edit resolves or creates a page and switches the message reference. Each
reference transition appends a `messenger_message_content_versions` record with
the previous content UUID. Reverting A to B to A reuses the original A page while
preserving all three revisions. Histories belong to individual messages, so two
messages can converge on the same page with different predecessors. Provider-only
representation changes append revisions too, without changing the public edit
timestamp. Deleting a message removes its revision records through the database
foreign key; its content pages remain. Garbage collection is deliberately absent.
