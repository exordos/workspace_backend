# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import pytest

from workspace.services import push_notifications


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (None, ""),
        ({"kind": "call"}, ""),
        ({"kind": "e2ee", "content": "opaque envelope"}, "Зашифрованное сообщение"),
    ],
)
def test_non_markdown_push_preview(payload, expected):
    assert push_notifications._preview_text(payload) == expected


MESSAGE_ID = "11111111-2222-4333-8444-555555555555"
QUOTE = f"[Bob](urn:quote:{MESSAGE_ID})"


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        (f"{QUOTE}\n\nReady to go", "Ready to go"),
        (f"{QUOTE}\n\nOne\n\n{QUOTE}\n\nTwo", "One\n\nTwo"),
        (f"[A\\] B](urn:quote:{MESSAGE_ID}?text={'a' * 900})\r\n\r\nOK", "OK"),
        (f"[Bob](urn:quote:{MESSAGE_ID}?text=)\n\nYes", "Yes"),
        (f"{QUOTE}\n\n", "Цитата"),
        (QUOTE, "Цитата"),
        (f"{QUOTE}\n\n{'a' * 767}🚀", "a" * 767),
        ("[Docs](https://example.org)\n\nText", "[Docs](https://example.org)\n\nText"),
        (f"Example: {QUOTE}", f"Example: {QUOTE}"),
        ("[Bob](urn:quote:invalid)", "[Bob](urn:quote:invalid)"),
    ],
    ids=[
        "reply",
        "multiple-replies",
        "long-selection",
        "empty-selection",
        "blank-reply",
        "quote-only",
        "utf8-boundary",
        "regular-link",
        "inline-example",
        "invalid-uuid",
    ],
)
def test_push_preview_skips_quote_headers_before_truncation(markdown, expected):
    payload = {"kind": "markdown", "content": markdown}
    assert push_notifications._preview_text(payload) == expected
    assert payload["content"] == markdown
