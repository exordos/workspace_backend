# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import re
import typing
import urllib.parse
import uuid

from workspace.messenger_api.dm import message_payloads

_QUOTE_CARD = re.compile(
    r"\[(?:\\.|[^\[\]\\])+\]\(urn:quote:"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"(?:\?(?-i:text=)((?:%[0-9a-f]{2}|[a-z0-9._~-])*))?\)[ \t]*",
    re.IGNORECASE,
)
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def _quote_targets(markdown: str) -> set[uuid.UUID]:
    lines = markdown.splitlines()
    targets = set()
    fence = ""
    for index, line in enumerate(lines):
        marker = _FENCE.fullmatch(line)
        if marker is not None:
            run, rest = marker.groups()
            if fence:
                if run.startswith(fence) and not rest.strip():
                    fence = ""
            elif run[0] == "~" or "`" not in rest:
                fence = run
            continue
        if fence or (index > 0 and lines[index - 1].strip()):
            continue
        if index + 1 < len(lines) and lines[index + 1].strip():
            continue
        quote = _QUOTE_CARD.fullmatch(line)
        if quote is None:
            continue
        if quote[2]:
            try:
                urllib.parse.unquote(quote[2], errors="strict")
            except UnicodeDecodeError:
                continue
        targets.add(uuid.UUID(quote[1]))
    return targets


def resolve_authors(
    session: typing.Any, project_id: object, message: typing.Any
) -> set[uuid.UUID]:
    if message.source_name != "native":
        return set()
    targets = _quote_targets(message_payloads.markdown_content(message.payload))
    if not targets:
        return set()

    # Reply URNs contain the public placement UUID. Resolve only messages the
    # sender can see in this topic, and use the persisted author, not the label.
    rows = session.execute(
        """
        SELECT DISTINCT original.author_uuid
        FROM messenger_api_user_messages_v1 AS original
        WHERE original.user_uuid=%s AND original.project_id=%s
          AND original.topic_uuid=%s AND original.uuid=ANY(%s::uuid[])
          AND original.visible AND original.author_uuid<>%s
        """,
        (
            message.user_uuid,
            project_id,
            message.topic_uuid,
            list(targets),
            message.user_uuid,
        ),
    ).fetchall()
    return {uuid.UUID(str(row["author_uuid"])) for row in rows}
