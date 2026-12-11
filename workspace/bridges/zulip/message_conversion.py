# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License.

"""Convert Markdown without fetching identities, attachments, or quoted messages.

Context contains server_url and original_url, plus optional mention_uuids
(id:<Zulip ID> or name:<name>), mention_names (Workspace UUID -> name),
stream_uuids (name), topic_uuids (channel>topic),
message_uuids (Zulip ID), stream_ids (name -> Zulip ID), dm_stream_uuids
(provider identity -> visible Workspace stream UUID), files (URL -> Workspace
file URN), stickers (upload URL -> catalog UUID -> verification result),
deleted_files and inaccessible_files (source URLs), linkifier_urls,
user_group_ids, and custom_emoji_names.
The optional messages mapping contains
original Zulip messages keyed by their string IDs, for full/partial quotes.
Reverse conversion produces canonical Markdown, not the original spelling.
Unsupported content remains a notice with a link to the original message.
"""

import base64
import bisect
import collections.abc
import re
import urllib.parse
import uuid

from workspace.bridges.zulip import poll_conversion
from workspace.common import emoji
from workspace.messenger_api.dm import message_payloads

_INLINE = (
    r"(?P<escape>\\[^\n])"
    r"|(?P<user>@_?\*\*[^*\n]+\*\*)"
    r"|(?P<group>@_?\*[^*\n]+\*)"
    r"|(?P<code>`+)"
    r"|(?P<channel>\#\*\*[^*\n]+\*\*)"
    r"|(?P<link>!?\[)"
    r"|(?P<url><?(?:https?://|/user_uploads/)[^\s<>`]+>?)"
    r"|(?P<math>\$\$.+?\$\$)"
    r"|(?P<time><time:[^>\n]+>)"
    r"|(?P<emoji>:[\w+-]+:)"
)
_QUOTE_HEADER = re.compile(
    r"(?:@_?\*\*(?P<name>[^|\n]+)\|(?P<author>\d+)\*\* \[[^\]\n]+\]"
    r"|\[(?P<linked_name>(?:\\[^\n]|[^\[\]\\\n])+)\])\((?P<url>\S+?)\)"
    r"(?: to @_?\*\*[^\n]+\*\*| in \[[^\n]+\]\([^\n]+\))?:\r?\n"
    r"(?= {0,3}(?:`{3,}|~{3,})[ \t]*quote[ \t]*\r?\n)"
)
_FENCE = re.compile(
    r" {0,3}(?P<marker>`{3,}(?=[^`\r\n]*\r?\n)|~{3,})"
    r"(?P<info>[^\r\n]*)\r?\n"
)
_REFERENCE_URN = re.compile(
    r"urn:(user|stream|topic|message|quote|file|image|video|forward):"
    r"([\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12})(?:\?(.*))?",
    re.IGNORECASE,
)
_SILENT_USER_LINK = re.compile(r'\]\(urn:user:[\da-f-]{36} "silent"\)', re.IGNORECASE)
_MAX_QUOTE_DEPTH = 32
STICKER_LABEL_PREFIX = "workspace-sticker:v1:"
STICKER_UNAVAILABLE = "**Sticker unavailable**"
_STICKER_UUID = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_STICKER_LABEL = re.compile(re.escape(STICKER_LABEL_PREFIX) + f"({_STICKER_UUID})")
_STICKER_URN_PREFIX = "urn:sticker:"
_STICKER_URN = re.compile(_STICKER_URN_PREFIX + f"({_STICKER_UUID})")
_SOURCE_QUOTE_DEFINITION = re.compile(
    r"^\[workspace-zulip-quote-(\d*)\]: "
    r"<urn:zulip-source:([\da-f-]{36}):([^<>\s]+)>\n\n"
)
PROVIDER_MESSAGE_REFERENCE_POLICY = "source-snapshots-v4"


class _ConversionLimitExceeded(Exception):
    pass


class _ConversionParts(list[str]):
    """Stop accumulating converted text before it exceeds the payload budget."""

    def __init__(self) -> None:
        super().__init__()
        self.length = 0

    def append(self, value: str) -> None:
        self.length += len(value)
        if self.length > message_payloads.MARKDOWN_CONTENT_MAX_LENGTH:
            raise _ConversionLimitExceeded
        super().append(value)


def _escape_label(value: str) -> str:
    return re.sub(r"([\\`*_{()\[\]#+.!|>~-])", r"\\\1", value)


def _poll_snapshot(
    questions: list[tuple[str, list[tuple[str, int | None]]]], *, closed: bool = False
) -> str:
    """Keep user text literal: a snapshot must never notify mentioned users."""
    lines: list[str] = []
    for question, options in questions:
        lines.extend((question,))
        for text, count in options:
            lines.append(
                f"- {text}" + (f" — {count} votes" if count is not None else "")
            )
        if not options or any(count is None for _, count in options):
            lines.append("Results unavailable")
        lines.append("")
    body = "\n".join(lines).rstrip()
    fence = "`" * max(
        3, 1 + max((len(m[0]) for m in re.finditer(r"`+", body)), default=0)
    )
    state = "closed; read-only" if closed else "read-only"
    result = f"Poll snapshot ({state})\n\n{fence}text\n{body}\n{fence}"
    if len(result) > message_payloads.MARKDOWN_CONTENT_MAX_LENGTH:
        raise ValueError("Poll snapshot exceeds the message limit")
    return result


def _zulip_poll_snapshot(message: dict, file_notices: dict[str, str | None]) -> str:
    """Export the point-in-time widget totals without voter identities."""
    observed = poll_conversion.read(message)
    if observed is None:
        source = message["content"].removeprefix("/poll").strip().splitlines()
        question = source[0] if source else "Poll"
        options: list[tuple[str, int | None]] = [(text, None) for text in source[1:]]
    else:
        question = observed.question or "Poll"
        options = [
            (text, len(observed.votes[key])) for key, text in observed.options.items()
        ]

    def literal(text: str) -> str:
        for url, notice in file_notices.items():
            if notice is not None:
                text = text.replace(url, notice)
        return text

    return _poll_snapshot(
        [(literal(question), [(literal(text), count) for text, count in options])]
    )


def _unescape(value: str) -> str:
    return re.sub(r"\\([\\`*_{()\[\]#+.!|>~-])", r"\1", value)


def _closing(text: str, start: int, opening: str, closing: str) -> int | None:
    depth = 1
    position = start + 1
    while position < len(text):
        character = text[position]
        if character == "\\":
            position += 2
            continue
        if character == opening:
            depth += 1
        elif character == closing:
            depth -= 1
            if depth == 0:
                return position
        position += 1
    return None


def _link(text: str, start: int) -> tuple[str, str, str, bool, int] | None:
    image = text[start] == "!"
    start += int(image)
    label_end = _closing(text, start, "[", "]")
    if label_end is None or text[label_end + 1 : label_end + 2] != "(":
        return None
    end = _closing(text, label_end + 1, "(", ")")
    if end is None:
        return None
    destination = text[label_end + 2 : end]
    parts = re.fullmatch(r"""(<[^>]*>|\S+?)(\s+(?:".*"|'.*'|\(.*\)))?""", destination)
    if parts is None:
        return None
    return (
        text[start + 1 : label_end],
        parts[1].removeprefix("<").removesuffix(">"),
        parts[2] or "",
        image,
        end + 1,
    )


def _markdown_link(
    label: str, target: str, title: str = "", image: bool = False
) -> str:
    return f"{'!' if image else ''}[{label}]({target}{title})"


def file_urn(identifier: object, content_type: str) -> str:
    """Classify provider attachments using their downloaded MIME type."""
    kind = content_type.lower().split("/", 1)[0]
    if kind not in ("image", "video"):
        kind = "file"
    return f"urn:{kind}:{identifier}"


def parse_url(target: str, base_url: str = "") -> urllib.parse.SplitResult | None:
    """Parse a message link, leaving malformed destinations as ordinary text."""
    try:
        return urllib.parse.urlsplit(urllib.parse.urljoin(base_url, target))
    except ValueError:
        return None


def zulip_upload_path(path: str) -> str | None:
    """Recover an upload identity; the authenticated download checks access."""
    if not path.startswith("/user_uploads/temporary/"):
        return path
    try:
        _, _, _, token, filename = path.split("/", 4)
        original, timestamp, signature = (
            base64.b16decode(token, casefold=True).decode().rsplit(":", 2)
        )
    except (ValueError, UnicodeError):
        return None
    decoded = urllib.parse.unquote(original)
    parts = decoded.split("/")
    if (
        not re.fullmatch(r"[0-9A-Za-z]+", timestamp)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", signature)
        or len(parts) < 3
        or not parts[0].isdigit()
        or any(part in ("", ".", "..") for part in parts)
        or re.search(r"[\x00-\x1f\x7f\\]", decoded)
        or urllib.parse.unquote(filename) != original.rsplit("/", 1)[-1]
    ):
        return None
    # The old signature grants no access here. Use only its path, under the
    # selected account's current authenticated attachment permissions.
    return "/user_uploads/" + urllib.parse.quote(original, safe="/")


def sticker_uuid_from_label(label: str) -> str | None:
    """Read the complete marker placed on a Zulip sticker upload."""
    match = _STICKER_LABEL.fullmatch(label)
    return match[1].lower() if match is not None else None


def _workspace_reference(target: str) -> tuple[str, str, str] | None:
    if sticker := _STICKER_URN.fullmatch(target):
        return "sticker", sticker[1].lower(), ""
    match = _REFERENCE_URN.fullmatch(target)
    if match is None:
        return None
    return match[1].lower(), match[2].lower(), match[3] or ""


def parse_snapshot(query: str) -> str | None:
    """Decode a forward snapshot, preserving malformed elements as text."""
    try:
        encoded = urllib.parse.parse_qs(query)["snapshot"][0]
        return base64.b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        ).decode()
    except (KeyError, ValueError):
        return None


def _url_target(token: str) -> str:
    target = token.removeprefix("<").removesuffix(">").rstrip(".,!?;:")
    while target.endswith(")") and target.count(")") > target.count("("):
        target = target[:-1]
    return target


_LINKS = r"\\[^\n]|!?\[|<?https?://[^\s<>`]+>?|/user_uploads/[^\s<>`]+"
_LINK_TOKENS = re.compile(_LINKS)
_QUOTE_MARKER = r" {0,3}>[ \t]?"
_QUOTE_PREFIX = re.compile(rf"^(?:{_QUOTE_MARKER})+", re.MULTILINE)
_LIST_ITEM = r" {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]+"
_CODE_FENCE = rf"^(?P<item>{_LIST_ITEM})?{_FENCE.pattern}"
_CODE_TOKENS = re.compile(
    rf"(?P<fence>{_CODE_FENCE})|(?P<indent>^(?: {{4}}| {{0,3}}\t)[ \t]*)"
    rf"|(?P<quote>(?:^{_QUOTE_MARKER}[^\n]*(?:\n|$))+)"
    r"|(?P<escape>\\[^\n])|(?P<inline>`+)",
    re.MULTILINE,
)
_HEADING = r" {0,3}#{1,6}(?=[ \t]|\r?\n|$)"
_THEMATIC_BREAK = r" {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})"
_SETEXT_UNDERLINE = r" {0,3}(?:=+|-+)[ \t]*"
_BLOCK_LINE = re.compile(rf"(?:{_HEADING}[^\r\n]*|{_THEMATIC_BREAK})")
_CODE_BOUNDARY = (
    rf"{_CODE_FENCE}|^{_QUOTE_MARKER}|\n[ \t]*\r?\n"
    rf"|^{_HEADING}|^ {{0,3}}(?:[-+*]|1[.)])[ \t]+"
    rf"|^(?:{_THEMATIC_BREAK}|{_SETEXT_UNDERLINE})\r?$"
)
_INDENTED_LINES = re.compile(r"(?:(?: {4}| {0,3}\t)[^\n]*(?:\n|$)|[ \t]*\r?\n)+")
_CodeSpans = list[tuple[int, int]]


def _quote_code_spans(text: str, marker: str, start: int, nesting: int) -> _CodeSpans:
    if marker not in text:
        return []
    depth = min(prefix[0].count(">") for prefix in _QUOTE_PREFIX.finditer(text))
    offsets: list[tuple[int, int]] = []
    removed = 0

    def strip_prefix(match: re.Match[str]) -> str:
        nonlocal removed
        position = match.start() - removed
        removed += len(match[0])
        offsets.append((position, removed))
        return ""

    body = re.sub(
        rf"^(?:{_QUOTE_MARKER}){{{depth}}}", strip_prefix, text, flags=re.MULTILINE
    )

    def source_position(position: int) -> int:
        index = bisect.bisect_right(offsets, (position, len(text))) - 1
        return start + position + offsets[index][1]

    return [
        (source_position(begin), source_position(end))
        for begin, end in _code_spans(body, marker, nesting + 1)
    ]


def _indented_code_start(text: str, match: re.Match[str], block_end: int) -> bool:
    start = match.start()
    if start == 0 or start == block_end:
        return True
    previous_start = text.rfind("\n", 0, start - 1) + 1
    previous = text[previous_start:start].rstrip("\r\n")
    if previous.strip():
        if _BLOCK_LINE.fullmatch(previous):
            return True
        if previous_start == block_end or not re.fullmatch(_SETEXT_UNDERLINE, previous):
            return False
        title_start = text.rfind("\n", 0, max(0, previous_start - 1)) + 1
        title = text[title_start:previous_start].rstrip("\r\n")
        return (
            re.match(r" {0,3}[^ \t]", title) is not None
            and _BLOCK_LINE.fullmatch(title) is None
            and re.match(_QUOTE_MARKER, title) is None
        )

    width = len(match[0].expandtabs(4))
    continuation_width = width
    lazy_continuation = False
    for line in reversed(text[:previous_start].splitlines()):
        if _BLOCK_LINE.fullmatch(line):
            break
        if item := re.match(_LIST_ITEM, line):
            return not (item.end() <= continuation_width and width < item.end() + 4)
        if not line.strip():
            if lazy_continuation:
                break
            continue
        indentation = line[: len(line) - len(line.lstrip(" \t"))]
        indentation_width = len(indentation.expandtabs(4))
        if indentation_width < 2:
            lazy_continuation = True
        else:
            continuation_width = min(continuation_width, indentation_width)
    return True


def _code_spans(text: str, marker: str, nesting: int = 0) -> _CodeSpans:
    if marker not in text:
        return []
    if nesting >= _MAX_QUOTE_DEPTH:
        return [(0, len(text))]
    spans: _CodeSpans = []
    position = block_end = 0
    while match := _CODE_TOKENS.search(text, position):
        start = match.start()
        position = match.end()
        if match.lastgroup == "fence":
            indentation = len((match["item"] or "").expandtabs(4))
            block = _fence_body(text, match, indentation=indentation)
            if block is None:
                position = len(text)
            else:
                info, body, position = block
                if info == "quote" or info == "spoiler" or info.startswith("spoiler "):
                    spans.extend(
                        (match.end() + begin, match.end() + end)
                        for begin, end in _code_spans(body, marker, nesting + 1)
                    )
                    block_end = position
                    continue
            block_end = position
        elif match.lastgroup == "quote":
            spans.extend(_quote_code_spans(match[0], marker, start, nesting))
            block_end = position
            continue
        elif match.lastgroup == "indent":
            if not _indented_code_start(text, match, block_end):
                continue
            indented = _INDENTED_LINES.match(text, start)
            if indented is None:
                continue
            position = indented.end()
        elif match.lastgroup == "inline":
            closing = re.compile(
                rf"{_CODE_BOUNDARY}|(?P<close>(?<!`){match[0]}(?!`))", re.MULTILINE
            ).search(text, position)
            if closing is None or closing.lastgroup != "close":
                continue
            position = closing.end()
        else:
            continue
        spans.append((start, position))
    return spans


def _in_code(position: int, spans: _CodeSpans) -> bool:
    index = bisect.bisect_right(spans, position, key=lambda span: span[0]) - 1
    return index >= 0 and position < spans[index][1]


def _message_links(
    text: str,
) -> collections.abc.Iterator[tuple[str, bool, str | None, int]]:
    position = 0
    while match := _LINK_TOKENS.search(text, position):
        position = match.end()
        token = match[0]
        if token.startswith("\\"):
            continue
        if token in ("[", "!["):
            link = _link(text, match.start())
            if link is not None:
                label, target, _, image, position = link
                yield target, image, label, match.start()
        else:
            yield _url_target(token), False, None, match.start()


def workspace_references(text: str) -> collections.abc.Iterator[tuple[str, str, str]]:
    """Yield parsed Workspace links; malformed references remain ordinary text."""
    code = _code_spans(text, _STICKER_URN_PREFIX)
    for target, _, _, position in _message_links(text):
        reference = _workspace_reference(target)
        if reference is not None and not (
            reference[0] == "sticker" and _in_code(position, code)
        ):
            yield reference


def get_zulip_file_links(
    message: dict, context: dict, *, include_quotes: bool = False
) -> list[tuple[str, str | None]]:
    """Return this message's attachment URLs and Markdown labels in occurrence order, excluding quotes.

    Context uses the same files mapping as conversion to recognize external
    file URLs. Repeated references are retained, as in the converted payload.
    """
    files = context.get("files", {})
    text = message["content"] if include_quotes else _without_quotes(message["content"])
    code = _code_spans(text, STICKER_LABEL_PREFIX)
    return [
        (target, label)
        for target, image, label, position in _message_links(text)
        if not (
            label is not None
            and sticker_uuid_from_label(label) is not None
            and _in_code(position, code)
        )
        and (url := parse_url(target)) is not None
        and (target in files or image or url.path.startswith("/user_uploads/"))
    ]


def get_zulip_files(
    message: dict, context: dict, *, include_quotes: bool = False
) -> list[str]:
    """Return attachment URLs in occurrence order."""
    return [
        target
        for target, _label in get_zulip_file_links(
            message, context, include_quotes=include_quotes
        )
    ]


def _reference_contents(kind: str, query: str) -> list[str]:
    if kind == "forward":
        snapshot = parse_snapshot(query)
        return [snapshot] if snapshot is not None else []
    if kind == "quote":
        return urllib.parse.parse_qs(query).get("text", [])
    return []


def _workspace_reference_documents(
    text: str,
) -> collections.abc.Iterator[tuple[str, list[tuple[str, str, str]]]]:
    contents = [text]
    for content in contents:
        references = list(workspace_references(content))
        yield content, references
        for kind, _identifier, query in references:
            contents.extend(_reference_contents(kind, query))


def workspace_reference_text(text: str) -> str:
    """Include references embedded in forward snapshots when resolving a message."""
    return "\n".join(content for content, _ in _workspace_reference_documents(text))


def workspace_message_references(
    text: str,
) -> collections.abc.Iterator[tuple[str, str, str]]:
    """Resolve each quote and forward snapshot as its own Markdown document."""
    for _, references in _workspace_reference_documents(text):
        yield from references


def get_workspace_files(payload: dict, *, include_quotes: bool = False) -> list[str]:
    """Return this message's file URNs in occurrence order, excluding quotes."""
    text = message_payloads.markdown_content(payload)
    text = workspace_reference_text(text) if include_quotes else _without_quotes(text)
    return [
        target
        for target, _, _, _ in _message_links(text)
        if (reference := _workspace_reference(target)) is not None
        and reference[0] in ("file", "image", "video")
    ]


def _fenced(text: str, start: int) -> tuple[str, str, int] | None:
    opening = _FENCE.match(text, start)
    if opening is None:
        return None
    return _fence_body(text, opening)


def _fence_body(
    text: str, opening: re.Match[str], *, indentation: int = 0
) -> tuple[str, str, int] | None:
    marker = opening["marker"]
    outdent = rf"(?=^ {{0,{indentation - 1}}}[^ \t\r\n])|" if indentation else ""
    closing = re.search(
        outdent
        + rf"^ {{{indentation},{indentation + 3}}}{marker[0]}{{{len(marker)},}}[ \t]*(?:\r?\n|$)",
        text[opening.end() :],
        re.MULTILINE,
    )
    if closing is None:
        return None
    body = text[opening.end() : opening.end() + closing.start()].removesuffix("\n")
    return opening["info"].strip(), body, opening.end() + closing.end()


def _without_quotes(text: str) -> str:
    output = []
    position = 0
    while position < len(text):
        header = _QUOTE_HEADER.match(text, position)
        block = _fenced(text, header.end() if header else position)
        if block is not None:
            info, content, end = block
            if info == "spoiler" or info.startswith("spoiler "):
                output.append("\n" + _without_quotes(content) + "\n")
            elif info != "quote":
                output.append(text[position:end])
        else:
            end = text.find("\n", position) + 1 or len(text)
            if not re.match(r" {0,3}>", text[position:end]):
                output.append(text[position:end])
        position = end
    return "".join(output)


def _blockquote(content: str) -> str:
    return "\n".join("> " + line if line else ">" for line in content.split("\n"))


def _quote_fence(content: str) -> str:
    longest = max((len(item) for item in re.findall(r"`+", content)), default=2)
    marker = "`" * max(3, longest + 1)
    return f"{marker}quote\n{content}\n{marker}"


def _near_id(url: str) -> str | None:
    parsed = parse_url(url)
    if parsed is None:
        return None
    match = re.search(r"(?:^|/)(?:near|with)/(\d+)(?:/|$)", parsed.fragment)
    return match[1] if match else None


def source_message_id(url: str, server_url: str) -> str | None:
    parsed = parse_url(url, server_url.rstrip("/") + "/")
    server = urllib.parse.urlsplit(server_url)
    if parsed is None or (parsed.scheme, parsed.netloc) != (
        server.scheme,
        server.netloc,
    ):
        return None
    identity = _near_id(parsed.geturl())
    if identity is not None and len(identity) <= 19:
        numeric_identity = int(identity)
        if 0 < numeric_identity < 2**63:
            return str(numeric_identity)
    return None


def _source_quote_uuid(url: str, stream_uuid: str, context: dict) -> str:
    message_id = source_message_id(url, context["server_url"])
    if context.get("project_uuid") and stream_uuid != "-" and message_id is not None:
        canonical = uuid.uuid5(
            uuid.UUID(context["project_uuid"]),
            f"{context['zulip_namespace']}:message:{message_id}",
        )
        return str(uuid.uuid5(canonical, stream_uuid))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, url))


def _source_quote_stream(url: str, context: dict) -> str:
    channel = re.search(
        r"(?:^|/)(?:channel|stream)/(\d+)(?:[-/]|$)",
        urllib.parse.urlsplit(url).fragment,
    )
    if channel is None or not context.get("project_uuid"):
        return context.get("quote_stream_uuid", "-")
    return str(
        uuid.uuid5(
            uuid.UUID(context["project_uuid"]),
            f"{context['zulip_namespace']}:stream:{channel[1]}",
        )
    )


def source_quote(identifier: str, snapshot: str) -> tuple[str, str, str] | None:
    definition = _SOURCE_QUOTE_DEFINITION.match(snapshot)
    if definition is None or identifier != definition[2]:
        return None
    address = urllib.parse.unquote(definition[3])
    url = parse_url(address)
    if (
        url is None
        or url.scheme not in ("http", "https")
        or not url.netloc
        or url.username is not None
        or re.search(r"[\s<>\x00-\x1f\x7f]", address)
        or _near_id(address) is None
    ):
        return None
    return definition[1], address, snapshot[definition.end() :]


def encode_hash(value: str) -> str:
    return urllib.parse.quote(value, safe="!*'-_").replace(".", ".2E").replace("%", ".")


class _ZulipToWorkspace:
    def __init__(
        self, message: dict, context: dict, *, compact_quotes: bool = False
    ) -> None:
        self.message = message
        self.context = context
        self.compact_quotes = compact_quotes
        self.has_nested_quote_cards = False
        self.unsupported = False
        self.uses_current_message = False
        linkifiers = context.get("linkifier_urls", {})
        pattern = _INLINE
        if linkifiers:
            words = "|".join(
                re.escape(word) for word in sorted(linkifiers, key=len, reverse=True)
            )
            pattern += rf"|(?P<linkifier>(?<!\w)(?:{words})(?!\w))"
        self.tokens = re.compile(pattern)

    def notice(self, description: str, *, block: bool = False) -> str:
        self.unsupported = True
        text = f"Not supported in Workspace: {description}"
        return text if block else f"({text})"

    def original_link(self) -> str:
        url = self.context["original_url"]
        if (
            len(url) + len("[Original message](urn:url:)")
            > message_payloads.MARKDOWN_CONTENT_MAX_LENGTH
        ):
            raise _ConversionLimitExceeded
        return _markdown_link("Original message", f"urn:url:{url}")

    def unavailable_file(self, target: str, label: str | None = None) -> str | None:
        if target in self.context.get("inaccessible_files", ()):
            reason = "access denied"
        elif target in self.context.get("deleted_files", ()):
            reason = "file deleted"
        elif target in self.context.get("oversized_file_paths", ()):
            reason = "file path too long"
        else:
            return None
        if not label:
            label = _escape_label(
                urllib.parse.unquote(
                    urllib.parse.urlsplit(target).path.rsplit("/", 1)[-1]
                )
            )
        return f"{label} ({reason})"

    def sticker_link(self, target: str, label: str) -> str | None:
        identifier = sticker_uuid_from_label(label)
        if identifier is None:
            return None
        verified = self.context.get("stickers", {}).get(target, {}).get(identifier)
        # Older prepared batches store False for verified deleted stickers.
        if verified is None:
            return None
        return _markdown_link("sticker", f"urn:sticker:{identifier}", image=True)

    def block_notice(self, description: str, source: str) -> str:
        parts = _ConversionParts()
        parts.append(self.notice(description, block=True))
        parts.append(self.block_files(source))
        return "".join(parts)

    def block_files(self, source: str) -> str:
        parts = _ConversionParts()
        for url, label in get_zulip_file_links({"content": source}, self.context):
            parts.append("\n\n")
            if (
                label is not None
                and (sticker := self.sticker_link(url, label)) is not None
            ):
                parts.append(sticker)
                continue
            unavailable = self.unavailable_file(url)
            if unavailable is not None:
                parts.append(unavailable)
                continue
            target = self.target(url)
            if target is None:
                parts.append(url)
                continue
            name = urllib.parse.unquote(
                urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
            )
            parts.append(
                _markdown_link(
                    _escape_label(name), target, image=target.startswith("urn:image:")
                )
            )
        return "".join(parts)

    def message_uuid(self, message_id: str) -> str:
        if message_id == str(self.message["id"]):
            self.uses_current_message = True
        mapped = self.context.get("message_uuids", {}).get(message_id)
        if mapped is not None:
            return mapped
        if self.context.get("strict_identities"):
            raise ValueError(f"No Workspace message mapping for {message_id}")
        host = urllib.parse.urlsplit(self.context["server_url"]).hostname
        if host is None:
            raise ValueError("server_url must contain a hostname")
        namespace = uuid.uuid5(uuid.NAMESPACE_DNS, host)
        return str(uuid.uuid5(namespace, message_id))

    def snapshot(
        self,
        content: str,
        author: str = "unknown",
        message_id: str | None = None,
        *,
        source_uuid: str | None = None,
    ) -> str:
        if source_uuid is not None:
            identifier = source_uuid
            self.uses_current_message = True
        elif message_id is not None:
            identifier = self.message_uuid(message_id)
        else:
            self.uses_current_message = True
            identifier = self.context.get("current_message_uuid") or self.message_uuid(
                str(self.message["id"])
            )
        label = _escape_label(author)
        prefix = _markdown_link(label, f"urn:forward:{identifier}?snapshot=")
        data = content.encode()
        encoded_length = (len(data) * 4 + 2) // 3
        if len(prefix) + encoded_length > message_payloads.MARKDOWN_CONTENT_MAX_LENGTH:
            raise _ConversionLimitExceeded
        encoded = base64.urlsafe_b64encode(data).decode().rstrip("=")
        target = f"urn:forward:{identifier}?snapshot={encoded}"
        return _markdown_link(label, target)

    def oversized_message(self) -> str:
        notice = self.notice("formatted message is too large", block=True)
        try:
            original = self.original_link()
        except _ConversionLimitExceeded:
            return notice
        suffix = f"\n\n{original}"
        limit = message_payloads.MARKDOWN_CONTENT_MAX_LENGTH
        if len(notice) + len(suffix) > limit:
            return notice
        source = self.message["content"]
        if len(notice) + len(source) + len(suffix) + 10 > limit:
            return notice + suffix
        longest = max((len(run[0]) for run in re.finditer(r"`+", source)), default=2)
        fence_length = max(3, longest + 1)
        if len(notice) + len(source) + len(suffix) + 2 * fence_length + 4 > limit:
            return notice + suffix
        fence = "`" * fence_length
        return f"{notice}\n\n{fence}\n{source}\n{fence}{suffix}"

    def target(self, target: str) -> str | None:
        files = self.context.get("files", {})
        if target in files:
            return files[target]
        url = parse_url(target, self.context["server_url"].rstrip("/") + "/")
        if url is None:
            return None
        absolute = url.geturl()
        server = urllib.parse.urlsplit(self.context["server_url"])
        if (url.scheme, url.netloc) == (server.scheme, server.netloc):
            message_id = _near_id(absolute)
            if message_id is not None:
                if self.context.get("provider_message_reference_policy"):
                    return f"urn:url:{absolute}"
                mapped = self.context.get("message_uuids", {}).get(message_id)
                if mapped is not None:
                    return f"urn:message:{mapped}"
                return f"urn:url:{absolute}"
            direct = re.search(
                r"(?:^|/)dm/(\d+(?:,\d+)*)(?:-[^/]*)?(?:/|$)", url.fragment
            )
            if direct and self.context.get("strict_identities"):
                users = sorted(
                    {int(value) for value in direct[1].split(",")}
                    | {int(self.context["own_user_id"])}
                )
                identifier = str(
                    uuid.uuid5(
                        uuid.UUID(self.context["zulip_namespace"]),
                        "dm:" + ",".join(map(str, users)),
                    )
                )
                mapped = self.context["dm_stream_uuids"].get(f"dm:{identifier}")
                if mapped is not None:
                    return f"urn:stream:{mapped}"
            match = re.search(
                r"(?:^|/)channel/(\d+)(?:-([^/]+))?(?:/topic/([^/]+))?", url.fragment
            )
            if match:
                channel = next(
                    (
                        name
                        for name, stream_id in self.context.get(
                            "stream_ids", {}
                        ).items()
                        if str(stream_id) == match[1]
                    ),
                    urllib.parse.unquote(
                        re.sub(r"\.([\da-fA-F]{2})", r"%\1", match[2] or "")
                    ),
                )
                if match[3] is not None:
                    topic = urllib.parse.unquote(
                        re.sub(r"\.([\da-fA-F]{2})", r"%\1", match[3])
                    )
                    mapped = self.context.get("topic_uuids", {}).get(
                        f"{channel}>{topic}"
                    )
                    if mapped is not None:
                        return f"urn:topic:{mapped}"
                elif channel in self.context.get("stream_uuids", {}):
                    return f"urn:stream:{self.context['stream_uuids'][channel]}"
        return f"urn:url:{absolute}"

    def inline(
        self,
        text: str,
        *,
        quoted: bool = False,
        literal: bool = False,
        literal_spans: _CodeSpans | None = None,
        offset: int = 0,
    ) -> str:
        if literal_spans is None:
            literal_spans = _code_spans(text, STICKER_LABEL_PREFIX)
        output = _ConversionParts()
        position = 0
        while match := self.tokens.search(text, position):
            output.append(text[position : match.start()])
            position = match.end()
            token = match[0]
            kind = match.lastgroup
            if kind == "code" and not literal:
                closing = re.search(rf"(?<!`){re.escape(token)}(?!`)", text[position:])
                if closing is None:
                    output.append(token)
                else:
                    end = position + closing.end()
                    output.append(
                        self.inline(
                            text[match.start() : end],
                            literal=True,
                            literal_spans=literal_spans,
                            offset=offset + match.start(),
                        )
                    )
                    position = end
            elif kind in ("user", "group") and literal:
                output.append(token)
            elif kind == "link":
                link = _link(text, match.start())
                if link is None:
                    output.append(token)
                    continue
                label, destination, title, image, position = link
                if sticker_uuid_from_label(label) is not None and _in_code(
                    offset + match.start(), literal_spans
                ):
                    output.append(text[match.start() : position])
                    continue
                if (sticker := self.sticker_link(destination, label)) is not None:
                    output.append(sticker)
                    continue
                unavailable = self.unavailable_file(destination, label)
                if unavailable is not None:
                    output.append(unavailable)
                    continue
                target = self.target(destination)
                if target is None:
                    output.append(text[match.start() : position])
                    continue
                output.append(
                    _markdown_link(
                        label, target, title, image or target.startswith("urn:image:")
                    )
                )
            elif kind == "url":
                target = _url_target(token)
                position = match.start() + len(target) + int(token.startswith("<"))
                if token.startswith("<") and text[position : position + 1] == ">":
                    position += 1
                unavailable = self.unavailable_file(target)
                if unavailable is not None:
                    output.append(unavailable)
                    continue
                urn = self.target(target)
                if urn is None:
                    output.append(text[match.start() : position])
                    continue
                label = (
                    urllib.parse.unquote(
                        urllib.parse.urlsplit(target).path.rsplit("/", 1)[-1]
                    )
                    if urn.startswith("urn:image:")
                    else target
                )
                output.append(
                    _markdown_link(label, urn, image=urn.startswith("urn:image:"))
                )
            elif kind == "user":
                silent = quoted or token.startswith("@_")
                value = token[4 if token.startswith("@_") else 3 : -2]
                name, separator, user_id = value.rpartition("|")
                if not separator:
                    name = value
                if not separator and name in ("all", "everyone", "channel", "topic"):
                    scope = "topic" if name == "topic" else "channel"
                    output.append(self.notice(f"{scope}-wide mention"))
                    continue
                key = f"id:{user_id}" if separator else f"name:{name}"
                mapped = self.context.get("mention_uuids", {}).get(key)
                if mapped is None:
                    output.append(self.notice(f"unresolved user {name}"))
                else:
                    if not name:
                        name = self.context.get("mention_names", {}).get(mapped)
                        if not name:
                            output.append(self.notice(f"unresolved user {value}"))
                            continue
                    output.append(
                        _markdown_link(
                            _escape_label(name),
                            f"urn:user:{mapped}",
                            ' "silent"' if silent else "",
                        )
                    )
            elif kind == "group":
                name = token[3 if token.startswith("@_") else 2 : -1]
                description = (
                    "mention of user group"
                    if name in self.context.get("user_group_ids", {})
                    else "unresolved user group"
                )
                output.append(self.notice(f"{description} {name}"))
            elif kind == "channel":
                value = token[3:-2]
                topic, separator, message_id = value.rpartition("@")
                if not separator:
                    topic = value
                label = "#" + topic.replace(">", " > ")
                if separator:
                    if (
                        self.context.get("provider_message_reference_policy")
                        and message_id.isdigit()
                    ):
                        target = (
                            f"urn:url:{self.context['server_url'].rstrip('/')}"
                            f"/#narrow/near/{message_id}"
                        )
                    else:
                        mapped = self.context.get("message_uuids", {}).get(message_id)
                        target = f"urn:message:{mapped}" if mapped else None
                elif ">" in topic:
                    mapped = self.context.get("topic_uuids", {}).get(topic)
                    target = f"urn:topic:{mapped}" if mapped else None
                else:
                    mapped = self.context.get("stream_uuids", {}).get(topic)
                    target = f"urn:stream:{mapped}" if mapped else None
                output.append(
                    _markdown_link(label, target)
                    if target
                    else self.notice(f"unresolved channel reference {value}")
                )
            elif kind == "math":
                output.append(self.notice("inline LaTeX"))
            elif kind == "time":
                output.append(self.notice(f"global time {token[6:-1]}"))
            elif kind == "emoji" and token[1:-1] in self.context.get(
                "custom_emoji_names", []
            ):
                output.append(self.notice(f"custom emoji {token[1:-1]}"))
            elif kind == "emoji" and self.context.get("normalize_emoji"):
                code = emoji.ZULIP_CODE_BY_NAME.get(token[1:-1])
                output.append(
                    "".join(chr(int(point, 16)) for point in code.split("-"))
                    if code
                    else token
                )
            elif kind == "linkifier":
                output.append(
                    _markdown_link(
                        token, f"urn:url:{self.context['linkifier_urls'][token]}"
                    )
                )
            else:
                output.append(token)
        output.append(text[position:])
        return "".join(output)

    def body(self, text: str, *, quoted: bool = False, depth: int = 0) -> str:
        if depth >= _MAX_QUOTE_DEPTH:
            raise _ConversionLimitExceeded
        command = re.match(r"^/(me|poll|todo)(?:\s|$)", text)
        if command:
            if command[1] == "poll" and not quoted:
                self.uses_current_message = True
                try:
                    snapshot = _zulip_poll_snapshot(
                        self.message,
                        {
                            url: self.unavailable_file(url)
                            for url in get_zulip_files(self.message, self.context)
                        },
                    )
                except ValueError:
                    raise _ConversionLimitExceeded from None
                return snapshot + self.block_files(text) + "\n\n" + self.original_link()
            return self.block_notice(
                {
                    "me": "/me action",
                    "poll": "interactive poll",
                    "todo": "collaborative to-do list",
                }[command[1]],
                text,
            )
        if (
            "\n" not in text
            and "`" not in text
            and re.search(r"(?<!\\)\$\$.+?\$\$", text)
        ):
            return self.block_notice("inline LaTeX", text)
        literal_spans = _code_spans(text, STICKER_LABEL_PREFIX)
        output = _ConversionParts()
        position = 0
        while position < len(text):
            header = _QUOTE_HEADER.match(text, position)
            block_start = header.end() if header else position
            block = _fenced(text, block_start)
            if block is not None:
                info, content, end = block
                if info == "quote":
                    if output and not "".join(output[-2:]).endswith("\n\n"):
                        output.append("\n")
                    message_id = _near_id(header["url"]) if header else None
                    author_name = (
                        header["name"] or _unescape(header["linked_name"])
                        if header
                        else ""
                    )
                    policy = self.context.get("provider_message_reference_policy")
                    source = (
                        self.target(header["url"])
                        if header is not None and self.context.get("strict_identities")
                        else None
                    )
                    if (
                        policy
                        and header is not None
                        and message_id is not None
                        and source
                        and source.startswith("urn:url:")
                    ):
                        quoted_body = self.body(content, quoted=True, depth=depth + 1)
                        if quoted and self.compact_quotes:
                            author = _escape_label(author_name)
                            output.append(_blockquote(author + "\n\n" + quoted_body))
                        else:
                            self.has_nested_quote_cards |= quoted
                            url = source.removeprefix("urn:url:")
                            stream_uuid = _source_quote_stream(url, self.context)
                            source_uuid = self.context.get("quote_placements", {}).get(
                                source_message_id(url, self.context["server_url"])
                            ) or _source_quote_uuid(url, stream_uuid, self.context)
                            encoded = urllib.parse.quote(url, safe="")
                            definition = (
                                f"[workspace-zulip-quote-{header['author'] or ''}]: "
                                f"<urn:zulip-source:{source_uuid}:{encoded}>"
                            )
                            output.append(
                                self.snapshot(
                                    definition + "\n\n" + quoted_body,
                                    author_name,
                                    source_uuid=source_uuid,
                                )
                            )
                    elif (
                        header is not None
                        and not policy
                        and message_id is not None
                        and urllib.parse.urlsplit(header["url"]).netloc
                        == urllib.parse.urlsplit(self.context["server_url"]).netloc
                        and urllib.parse.urlsplit(header["url"]).scheme
                        == urllib.parse.urlsplit(self.context["server_url"]).scheme
                        and (
                            not self.context.get("strict_identities")
                            or message_id in self.context["message_uuids"]
                        )
                    ):
                        target = f"urn:quote:{self.message_uuid(message_id)}"
                        original = self.context.get("messages", {}).get(message_id)
                        partial = original is None or content != original["content"]
                        if partial and _without_quotes(content) != content:
                            # Fragment URNs hold plain text; nested blocks need a snapshot.
                            output.append(
                                self.snapshot(
                                    self.body(content, quoted=True, depth=depth + 1),
                                    author_name,
                                    message_id,
                                )
                            )
                        else:
                            selected = content
                            if partial:
                                selected = self.inline(content, quoted=True)
                            if partial and _SILENT_USER_LINK.search(selected):
                                # Text fragments are plain text in clients; a
                                # snapshot keeps the clickable user reference.
                                output.append(
                                    self.snapshot(selected, author_name, message_id)
                                )
                            else:
                                if partial:
                                    target += "?text=" + urllib.parse.quote(
                                        selected, safe=""
                                    )
                                output.append(
                                    _markdown_link(_escape_label(author_name), target)
                                )
                    else:
                        converted = (
                            self.body(content, quoted=True, depth=depth + 1)
                            if policy and header is not None and message_id is not None
                            else self.inline(content, quoted=True)
                        )
                        if quoted and policy:
                            output.append(_blockquote(converted))
                        else:
                            output.append(self.snapshot(converted))
                        if header is not None and self.context.get("strict_identities"):
                            output.append(
                                ("\n\n" if policy and message_id is not None else "\n")
                                + (
                                    _markdown_link(_escape_label(author_name), source)
                                    if source is not None
                                    else header[0].rstrip("\r\n")
                                )
                            )
                elif info == "math":
                    output.append(self.block_notice("LaTeX block", text[position:end]))
                else:
                    output.append(
                        self.inline(
                            text[position:end],
                            literal=True,
                            literal_spans=literal_spans,
                            offset=position,
                        )
                    )
                    position = end
                    continue
                if text[end - 1] == "\n":
                    output.append("\n")
                    if info == "quote" and end < len(text) and text[end] != "\n":
                        output.append("\n")
                position = end
                continue
            line_end = text.find("\n", position) + 1 or len(text)
            if re.match(r" {0,3}>", text[position:line_end]):
                lines = []
                while re.match(r" {0,3}>", text[position:line_end]):
                    lines.append(re.sub(r"^ {0,3}> ?", "", text[position:line_end]))
                    position = line_end
                    line_end = text.find("\n", position) + 1 or len(text)
                content = "".join(lines)
                converted = self.inline(content.removesuffix("\n"), quoted=True)
                if quoted and self.context.get("provider_message_reference_policy"):
                    output.append(_blockquote(converted))
                else:
                    output.append(self.snapshot(converted))
                if content.endswith("\n"):
                    output.append("\n")
            else:
                output.append(
                    self.inline(
                        text[position:line_end],
                        quoted=quoted,
                        literal_spans=literal_spans,
                        offset=position,
                    )
                )
                position = line_end
        return "".join(output)


def zulip_to_workspace(message: dict, context: dict) -> dict[str, str]:
    """Convert a Zulip API Markdown message to a Workspace Markdown payload."""
    return zulip_to_workspace_cached(message, context)[0]


def zulip_to_workspace_cached(
    message: dict, context: dict
) -> tuple[dict[str, str], bool]:
    """Return the payload and whether it is independent of this message's identity."""
    for compact_quotes in (False, True):
        converter = _ZulipToWorkspace(message, context, compact_quotes=compact_quotes)
        try:
            if len(message["content"]) > message_payloads.MARKDOWN_CONTENT_MAX_LENGTH:
                raise _ConversionLimitExceeded
            content = converter.body(message["content"])
            if converter.unsupported:
                content = content.rstrip() + "\n\n" + converter.original_link()
            if len(content) > message_payloads.MARKDOWN_CONTENT_MAX_LENGTH:
                raise _ConversionLimitExceeded
        except _ConversionLimitExceeded:
            if not compact_quotes and converter.has_nested_quote_cards:
                continue
            content = converter.oversized_message()
        break
    payload = message_payloads.MarkdownPayload(content=content)
    reusable = not (
        converter.unsupported
        or converter.uses_current_message
        or str(message["id"]) in message["content"]
    )
    return {"kind": payload.kind, "content": payload.content}, reusable


def _reverse_lookup(context: dict, mapping: str, value: str) -> str:
    for key, mapped in context.get(mapping, {}).items():
        if mapped == value:
            return key
    raise ValueError(f"No Zulip mapping for {mapping}: {value}")


def _message_quote(source: dict, message_id: str, content: str, server_url: str) -> str:
    base_url = server_url.rstrip("/")
    url = f"{base_url}/#narrow/near/{message_id}"
    if source["type"] == "stream":
        channel = encode_hash(
            f"{source['stream_id']}-{source['display_recipient'].replace(' ', '-')}"
        )
        topic = encode_hash(source["subject"])
        url = f"{base_url}/#narrow/channel/{channel}/topic/{topic}/near/{message_id}"
    author = source["sender_full_name"]
    return (
        f"@_**{author}|{source['sender_id']}** [said]({url}):\n{_quote_fence(content)}"
    )


def workspace_to_zulip(payload: dict, context: dict) -> str:
    """Convert a Workspace Markdown payload to canonical Zulip Markdown.

    Identity and file URNs require their context mappings. Full quotes also
    require the referenced original messages; notices are not reversible.
    """
    model = message_payloads.WORKSPACE_MESSAGE_PAYLOAD_TYPE.from_simple_type(payload)
    if model.kind == "poll":
        canonical = message_payloads.WORKSPACE_MESSAGE_PAYLOAD_TYPE.to_simple_type(
            model
        )
        if poll_conversion.compatible(canonical):
            return poll_conversion.command(canonical)
        state = context.get("poll_state")
        counts = (
            {q["question_uuid"]: q["option_counts"] for q in state["questions"]}
            if state
            else {}
        )
        snapshot = _poll_snapshot(
            [
                (
                    q["text"],
                    [
                        (
                            o["text"],
                            counts[str(q["uuid"])][str(o["uuid"])] if state else None,
                        )
                        for o in q["options"]
                    ],
                )
                for q in model.questions
            ],
            closed=state["is_closed"] if state else model.closed_at is not None,
        )
        return (
            "This poll is not fully supported in Zulip. "
            "[View and vote in Workspace]("
            + context["workspace_message_url"]
            + ")\n\n"
            + snapshot
        )
    if model.kind != "markdown":
        raise ValueError("Only Markdown messages can be converted to Zulip")

    def convert(label: str, target: str, title: str, image: bool) -> str | None:
        if not target.startswith("urn:"):
            return None
        kind, _, value = target[4:].partition(":")
        if kind == "url":
            if parse_url(value) is None:
                return None
            return _markdown_link(label, value, title, image)
        reference = _workspace_reference(target)
        if reference is None:
            return (
                STICKER_UNAVAILABLE if target.startswith(_STICKER_URN_PREFIX) else None
            )
        kind, identifier, query = reference
        if kind == "sticker":
            destination = context.get("stickers", {}).get(identifier)
            if destination is None:
                return STICKER_UNAVAILABLE
            return _markdown_link(
                STICKER_LABEL_PREFIX + identifier, destination, image=True
            )
        if kind == "user":
            prefix = (
                "@_" if title.strip() in ('"silent"', "'silent'", "(silent)") else "@"
            )
            if context.get("strict_identities"):
                if identifier not in context["user_ids"]:
                    raise ValueError(
                        f"No unambiguous Zulip user mapping for {identifier}"
                    )
                return f"{prefix}**|{context['user_ids'][identifier]}**"
            key = _reverse_lookup(context, "mention_uuids", identifier)
            name = _unescape(label)
            return (
                f"{prefix}**{name}|{key[3:]}**"
                if key.startswith("id:")
                else f"{prefix}**{name}**"
            )
        if kind in ("stream", "topic"):
            urls = context.get("stream_urls" if kind == "stream" else "topic_urls", {})
            if identifier in urls:
                return _markdown_link(label, urls[identifier], title)
            mapping = "stream_uuids" if kind == "stream" else "topic_uuids"
            name = _reverse_lookup(context, mapping, identifier.rsplit(":", 1)[-1])
            if _unescape(label) != "#" + name.replace(">", " > "):
                channel, separator, topic = name.partition(">")
                stream_id = context["stream_ids"][channel]
                slug = encode_hash(f"{stream_id}-{channel.replace(' ', '-')}")
                target = f"{context['server_url'].rstrip('/')}/#narrow/channel/{slug}"
                if separator:
                    target += "/topic/" + encode_hash(topic)
                return _markdown_link(label, target, title)
            return f"#**{name}**"
        if kind in ("file", "image", "video"):
            files = context.get("files", {})
            destination = next(
                (
                    url
                    for url, urn in files.items()
                    if urn.partition("?")[0] == target.partition("?")[0]
                ),
                None,
            )
            if destination is None:
                raise ValueError(f"No Zulip file mapping for {target}")
            return _markdown_link(label, destination, title, image)
        if kind == "forward":
            snapshot = parse_snapshot(query)
            if snapshot is None:
                return None
            original = source_quote(identifier, snapshot)
            if original is not None:
                author, url, excerpt = original
                excerpt = workspace_to_zulip(
                    {"kind": "markdown", "content": excerpt},
                    context,
                )
                if author and source_message_id(url, context.get("server_url", "")):
                    header = f"@_**{_unescape(label)}|{author}** [said]({url})"
                else:
                    header = _markdown_link(label, url)
                return f"{header}:\n{_quote_fence(excerpt)}"
            content = workspace_to_zulip(
                {"kind": "markdown", "content": snapshot}, context
            )
            message_id = context.get("message_ids", {}).get(identifier)
            if message_id is None:
                message_id = next(
                    (
                        key
                        for key, value in context.get("message_uuids", {}).items()
                        if value == identifier
                    ),
                    None,
                )
            source = context.get("messages", {}).get(message_id)
            if (
                source is not None
                and label != "unknown"
                and (
                    _SILENT_USER_LINK.search(snapshot)
                    or any(
                        kind in ("quote", "forward")
                        for kind, _identifier, _query in workspace_references(snapshot)
                    )
                )
            ):
                return _message_quote(
                    source, message_id, content, context["server_url"]
                )
            return _quote_fence(content)
        if kind in ("message", "quote"):
            message_id = context.get("message_ids", {}).get(identifier)
            if message_id is None:
                message_id = _reverse_lookup(context, "message_uuids", identifier)
            base_url = context["server_url"].rstrip("/")
            if kind == "message":
                name = _unescape(label).removeprefix("#").replace(" > ", ">")
                if label.startswith("#") and name in context.get("topic_uuids", {}):
                    return f"#**{name}@{message_id}**"
                return _markdown_link(
                    label, f"{base_url}/#narrow/near/{message_id}", title
                )
            source = context["messages"][message_id]
            selected = urllib.parse.parse_qs(query).get("text")
            content = selected[0] if selected else source["content"]
            if selected and context.get("strict_identities"):
                content = workspace_to_zulip(
                    {"kind": "markdown", "content": content}, context
                )
            return _message_quote(source, message_id, content, base_url)

        return None

    def workspace_text(text: str) -> str:
        if not context.get("normalize_emoji"):
            return text

        def replace_emoji(match: re.Match[str]) -> str:
            code = emoji.code_for_name(match[1])
            if code is None:
                return match[0]
            name = emoji.ZULIP_NAME_BY_CODE.get(code)
            return (
                f":{name}:"
                if name
                else "".join(chr(int(point, 16)) for point in code.split("-"))
            )

        return re.sub(r":([\w+-]+):", replace_emoji, text)

    text = model.content
    code = _code_spans(text, _STICKER_URN_PREFIX)
    output = []
    position = 0
    tokens = re.compile(r"\\[^\n]|!?\[")
    while match := tokens.search(text, position):
        output.append(workspace_text(text[position : match.start()]))
        position = match.end()
        link = _link(text, match.start()) if not match[0].startswith("\\") else None
        if link is None:
            output.append(match[0])
        else:
            label, target, title, image, position = link
            converted = (
                None
                if target.startswith(_STICKER_URN_PREFIX)
                and _in_code(match.start(), code)
                else convert(label, target, title, image)
            )
            output.append(
                text[match.start() : position] if converted is None else converted
            )
    output.append(workspace_text(text[position:]))
    return "".join(output)
