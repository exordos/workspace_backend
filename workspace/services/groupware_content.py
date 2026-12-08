# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import collections.abc
import dataclasses
import datetime
import email.headerregistry
import email.message
import email.parser
import email.policy
import email.utils
import typing
import uuid
import zoneinfo

import icalendar

from workspace.calendar_api import models as calendar_models
from workspace.mail_api.dm import payloads as mail_payloads


ALL_DAY_ZONE = "X-EXORDOS-ALL-DAY-TZID"


@dataclasses.dataclass(frozen=True)
class Attachment:
    name: str
    content_type: str
    body: bytes = dataclasses.field(repr=False)
    content_id: str | None = None


@dataclasses.dataclass(frozen=True)
class IncomingMail:
    from_address: str
    to_addresses: list[str]
    cc_addresses: list[str]
    subject: str
    message_id: str
    sent_at: datetime.datetime | None
    payload: mail_payloads.MultipartPayload = dataclasses.field(repr=False)
    attachments: list[Attachment] = dataclasses.field(repr=False)


def _addresses(message: email.message.EmailMessage, field: str) -> list[str]:
    return [
        address.addr_spec
        for header in message.get_all(field, [])
        for address in getattr(header, "addresses", ())
        if address.username and address.domain and len(address.addr_spec) <= 2048
    ]


def _body_text(part: email.message.MIMEPart) -> str:
    data = typing.cast(bytes, part.get_payload(decode=True)) or b""
    try:
        text = data.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        text = data.decode("utf-8", errors="replace")
    # PostgreSQL JSONB cannot store NUL in a text value.
    return text.replace("\x00", "")


_INLINE_IMAGE_TYPES = {"image/gif", "image/jpeg", "image/png", "image/webp"}


def _related_body_images(
    message: email.message.EmailMessage, html_body: email.message.MIMEPart | None
) -> dict[int, str]:
    if html_body is None:
        return {}
    # Only associate direct image siblings in the selected HTML body's related
    # container. A forwarded email or another alternative can reuse an ID.
    stack: list[tuple[email.message.MIMEPart, email.message.MIMEPart | None]] = [
        (message, None)
    ]
    while stack:
        part, related = stack.pop()
        if part is html_body:
            if related is None:
                return {}
            images: dict[str, int | None] = {}
            for item in related.iter_parts():
                if (
                    item.is_attachment()
                    or item.get_content_type() not in _INLINE_IMAGE_TYPES
                ):
                    continue
                header = str(item.get("Content-ID", "")).strip()
                if not (header.startswith("<") and header.endswith(">")):
                    continue
                cid = header[1:-1]
                if not 0 < len(cid) <= 255 or any(
                    not 33 <= ord(char) <= 126 or char in "<>" for char in cid
                ):
                    continue
                # An ambiguous ID must not resolve to a different image.
                images[cid] = None if cid in images else id(item)
            return {
                part_id: cid for cid, part_id in images.items() if part_id is not None
            }
        if part.get_content_maintype() == "multipart":
            if part.get_content_subtype() == "related":
                related = part
            stack.extend((child, related) for child in part.iter_parts())
    return {}


def parse_mail(data: bytes, *, body_sections_only: bool = False) -> IncomingMail:
    parsed = typing.cast(
        email.message.EmailMessage,
        email.parser.BytesParser(policy=email.policy.default).parsebytes(data),
    )
    parts: list[mail_payloads.TextPart | mail_payloads.HtmlPart] = []
    bodies: collections.abc.Iterator[email.message.MIMEPart]
    related_images = {}
    if body_sections_only:
        bodies = parsed.iter_parts()
    else:
        plain = parsed.get_body(preferencelist=("plain",))
        html = parsed.get_body(preferencelist=("html",))
        related_images = _related_body_images(parsed, html)
        bodies = (part for part in (plain, html) if part is not None)
    for part in bodies:
        if part.get_content_subtype() == "plain":
            parts.append(mail_payloads.TextPart(content=_body_text(part)))
        else:
            parts.append(mail_payloads.HtmlPart(content=_body_text(part)))
    attachments = []
    for part in () if body_sections_only else parsed.walk():
        content = part.get_payload(decode=True)
        if not isinstance(content, bytes):
            continue
        name = part.get_filename()
        content_id = related_images.get(id(part))
        if name is not None or part.is_attachment() or content_id is not None:
            attachments.append(
                Attachment(
                    name or "attachment", part.get_content_type(), content, content_id
                )
            )
    date = parsed["Date"]
    sent_at = (
        date.datetime if isinstance(date, email.headerregistry.DateHeader) else None
    )
    if sent_at is not None:
        sent_at = (
            sent_at.replace(tzinfo=datetime.timezone.utc)
            if sent_at.utcoffset() is None
            else sent_at.astimezone(datetime.timezone.utc)
        )
    return IncomingMail(
        from_address=next(iter(_addresses(parsed, "From")), ""),
        to_addresses=_addresses(parsed, "To"),
        cc_addresses=_addresses(parsed, "Cc"),
        subject=str(parsed.get("Subject", ""))[:2048],
        message_id=str(parsed.get("Message-ID", "")),
        sent_at=sent_at,
        payload=mail_payloads.MultipartPayload(parts=parts),
        attachments=attachments,
    )


def compose_mail(
    message_uuid: uuid.UUID,
    sender: str,
    to: list[str],
    cc: list[str],
    subject: str,
    payload: mail_payloads.MultipartPayload,
    attachments: collections.abc.Iterable[Attachment],
) -> email.message.EmailMessage:
    _, separator, domain = sender.rpartition("@")
    if not separator or not domain:
        raise ValueError("Invalid outgoing mail address")
    outgoing = email.message.EmailMessage(policy=email.policy.SMTP)
    outgoing["Message-ID"] = f"<{message_uuid}@{domain}>"
    outgoing["Date"] = email.utils.formatdate(usegmt=True)
    outgoing["From"] = sender
    if to:
        outgoing["To"] = ", ".join(to)
    if cc:
        outgoing["Cc"] = ", ".join(cc)
    outgoing["Subject"] = subject
    plain = "\n".join(part.content for part in payload.parts if part.KIND == "text")
    html = "\n".join(part.content for part in payload.parts if part.KIND == "html")
    if plain or not html:
        outgoing.set_content(plain)
        if html:
            outgoing.add_alternative(html, subtype="html")
    else:
        outgoing.set_content(html, subtype="html")
    for attachment in attachments:
        media, subtype = attachment.content_type.split("/", 1)
        outgoing.add_attachment(
            attachment.body, media, subtype, filename=attachment.name
        )
    return outgoing


def _utc(
    value: datetime.datetime | datetime.date, zone: datetime.tzinfo
) -> datetime.datetime:
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.combine(value, datetime.time(), tzinfo=zone)
    elif value.tzinfo is None:
        value = value.replace(tzinfo=zone)
    return value.astimezone(datetime.timezone.utc)


def parse_event(
    data: str, calendar_zone: datetime.tzinfo
) -> calendar_models.EventPayload | None:
    events = icalendar.Calendar.from_ical(data).walk("VEVENT")
    if len(events) != 1:
        return None
    event = events[0]
    if event.keys() & {"RRULE", "RDATE", "EXRULE", "EXDATE", "RECURRENCE-ID"}:
        return None
    return event_payload(event, calendar_zone)


def event_timezone(
    component: icalendar.Component, fallback: datetime.tzinfo
) -> str | None:
    start = component.decoded("DTSTART")
    zone = (start.tzinfo if isinstance(start, datetime.datetime) else None) or fallback
    if zone == datetime.timezone.utc:
        return "UTC"
    return getattr(zone, "key", None)


def event_payload(
    event: icalendar.Component, calendar_zone: datetime.tzinfo
) -> calendar_models.EventPayload | None:
    if event.get("STATUS") == "CANCELLED" or "DTSTART" not in event:
        return None
    raw_start = event.decoded("DTSTART")
    if "DTEND" in event:
        raw_end = event.decoded("DTEND")
    elif "DURATION" in event:
        raw_end = raw_start + event.decoded("DURATION")
    elif not isinstance(raw_start, datetime.datetime):
        raw_end = raw_start + datetime.timedelta(days=1)
    else:
        return None
    if not isinstance(raw_start, datetime.datetime) and ALL_DAY_ZONE in event:
        calendar_zone = zoneinfo.ZoneInfo(str(event[ALL_DAY_ZONE]))
    start = _utc(raw_start, calendar_zone)
    end = _utc(raw_end, calendar_zone)
    if start >= end:
        return None
    return calendar_models.EventPayload(
        title=str(event.get("SUMMARY", ""))[:1024] or "Untitled event",
        description=str(event["DESCRIPTION"]) if "DESCRIPTION" in event else None,
        location=str(event["LOCATION"])[:2048] if "LOCATION" in event else None,
        starts_at=start,
        ends_at=end,
        all_day=True if not isinstance(raw_start, datetime.datetime) else None,
        time_zone=event_timezone(event, calendar_zone)
        if (
            not isinstance(raw_start, datetime.datetime)
            or raw_start.tzinfo is None
            or event["DTSTART"].params.get("TZID")
        )
        else None,
    )


def write_event_payload(
    component: icalendar.Component,
    payload: calendar_models.EventPayload,
    zone: datetime.tzinfo,
) -> None:
    all_day = payload.all_day
    if all_day is None and "DTSTART" in component:
        all_day = not isinstance(component.decoded("DTSTART"), datetime.datetime)
    original_start = component.get("DTSTART")
    floating_zone = getattr(zone, "key", None) or (
        "UTC" if zone == datetime.timezone.utc else None
    )
    day_zone = payload.time_zone
    if (
        all_day
        and payload.all_day is None
        and not day_zone
        and ALL_DAY_ZONE in component
    ):
        day_zone = str(component[ALL_DAY_ZONE])
    if day_zone:
        zone = zoneinfo.ZoneInfo(day_zone)
    elif original_start is not None and original_start.params.get("TZID"):
        zone = original_start.dt.tzinfo
    elif not all_day and (
        original_start is None or getattr(original_start.dt, "tzinfo", None) is not None
    ):
        zone = datetime.timezone.utc
    start, end = payload.starts_at.astimezone(zone), payload.ends_at.astimezone(zone)
    previous_zone = component.pop(ALL_DAY_ZONE, None)
    if all_day:
        # DATE has no TZID parameter. Keep its civil date interoperable
        # and retain a distinct Workspace interpretation on this VEVENT.
        if start.time() != datetime.time() or end.time() != datetime.time():
            raise ValueError("All-day bounds must be local midnight")
        if day_zone and (day_zone != floating_zone or previous_zone):
            component.add(ALL_DAY_ZONE, day_zone)
        start, end = start.date(), end.date()
        if start >= end:
            raise ValueError("All-day events require an exclusive end date")
    elif (
        original_start is not None
        and (not payload.time_zone or payload.time_zone == floating_zone)
        and (
            isinstance(original_start.dt, datetime.datetime)
            and original_start.dt.tzinfo is None
        )
    ):
        start, end = start.replace(tzinfo=None), end.replace(tzinfo=None)

    for name, value in (
        ("DTSTAMP", datetime.datetime.now(datetime.timezone.utc)),
        ("DTSTART", start),
        ("DTEND", end),
        ("SUMMARY", payload.title),
        ("DESCRIPTION", payload.description),
        ("LOCATION", payload.location),
    ):
        component.pop(name, None)
        if value is not None:
            component.add(name, value)
    component.pop("DURATION", None)
    sequence = int(component.pop("SEQUENCE", -1))
    component.add("SEQUENCE", sequence + 1)


def add_timezone(document: icalendar.Calendar, event: icalendar.Component) -> None:
    tzid = event["DTSTART"].params.get("TZID")
    if tzid and not any(
        item.get("TZID") == tzid for item in document.walk("VTIMEZONE")
    ):
        document.add_component(
            icalendar.Timezone.from_tzinfo(event.decoded("DTSTART").tzinfo, tzid=tzid)
        )


def compose_event(
    event_uuid: uuid.UUID,
    payload: calendar_models.EventPayload,
    original: str | None = None,
    *,
    zone: datetime.tzinfo = datetime.timezone.utc,
) -> str:
    event: icalendar.Component
    if original is None:
        document = icalendar.Calendar()
        document.add("VERSION", "2.0")
        document.add("PRODID", "-//Exordos//Workspace//EN")
        event = icalendar.Event()
        event.add("UID", f"workspace-{event_uuid}")
        document.add_component(event)
    else:
        document, event = editable_event(original)
    write_event_payload(event, payload, zone)
    add_timezone(document, event)
    return document.to_ical().decode("utf-8")


def editable_event(data: str) -> tuple[icalendar.Calendar, icalendar.Component]:
    document = icalendar.Calendar.from_ical(data)
    (event,) = document.walk("VEVENT")
    if "ATTENDEE" in event or event.keys() & {
        "RRULE",
        "RDATE",
        "EXRULE",
        "EXDATE",
        "RECURRENCE-ID",
    }:
        raise ValueError("Workspace edits only single events without attendees")
    return document, event
