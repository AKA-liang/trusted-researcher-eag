"""Normalization for EML, MBOX, and Outlook MSG evidence containers."""

from __future__ import annotations

from dataclasses import dataclass
from email import policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path
import mailbox
import mimetypes
import tempfile
from typing import Any

from lxml import html as lxml_html

from .legacy_office import OLE_SIGNATURE


class EmailExtractionError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class EmailAttachment:
    filename: str
    content_type: str
    body: bytes
    message_index: int
    content_id: str | None = None


@dataclass(frozen=True, slots=True)
class EmailDocument:
    kind: str
    markdown: bytes
    message_count: int
    attachments: tuple[EmailAttachment, ...]
    warnings: tuple[str, ...]


def detect_email_kind(body: bytes, content_type: str, *, filename: str = "") -> str | None:
    media_type = content_type.split(";", 1)[0].casefold()
    suffix = Path(filename).suffix.casefold()
    if media_type == "application/vnd.ms-outlook" or (
        suffix == ".msg" and body.startswith(OLE_SIGNATURE)
    ):
        return "msg"
    if media_type in {"application/mbox", "application/x-mbox"} or suffix == ".mbox":
        return "mbox"
    if media_type == "message/rfc822" or suffix == ".eml":
        return "eml"
    header = body[:8192].lower()
    if any(header.startswith(value) for value in (b"from:", b"received:", b"return-path:")) and (
        b"\nsubject:" in header or b"\nto:" in header
    ):
        return "eml"
    if body.startswith(b"From ") and b"\nFrom " in body:
        return "mbox"
    return None


def _html_text(value: bytes | str) -> str:
    try:
        document = lxml_html.fromstring(value)
    except (TypeError, ValueError):
        return ""
    for element in document.xpath("//script|//style|//noscript|//template"):
        parent = element.getparent()
        if parent is not None:
            parent.remove(element)
    return "\n".join(
        line for line in (" ".join(document.itertext())).splitlines() if line.strip()
    ).strip()


def _addresses(message: Message, header: str) -> str:
    values = message.get_all(header, [])
    return ", ".join(
        address or name for name, address in getaddresses(values) if address or name
    )


def _message_body(message: Message) -> tuple[str, list[EmailAttachment]]:
    attachments: list[EmailAttachment] = []
    plain: list[str] = []
    html_values: list[str] = []
    parts = message.walk() if message.is_multipart() else [message]
    for part in parts:
        if part.is_multipart():
            continue
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        content_type = part.get_content_type()
        payload = part.get_payload(decode=True) or b""
        if disposition == "attachment" or filename:
            attachments.append(
                EmailAttachment(
                    filename=filename or f"attachment-{len(attachments) + 1}",
                    content_type=content_type or "application/octet-stream",
                    body=payload,
                    message_index=0,
                    content_id=part.get("Content-ID"),
                )
            )
            continue
        try:
            value = part.get_content()  # type: ignore[attr-defined]
        except (AttributeError, LookupError, UnicodeError):
            value = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if content_type == "text/plain":
            plain.append(str(value).strip())
        elif content_type == "text/html":
            html_values.append(_html_text(value))
    return "\n\n".join(value for value in (plain or html_values) if value), attachments


def _render_message(message: Message, index: int) -> tuple[list[str], list[EmailAttachment]]:
    body, attachments = _message_body(message)
    attachments = [
        EmailAttachment(
            filename=item.filename,
            content_type=item.content_type,
            body=item.body,
            message_index=index,
            content_id=item.content_id,
        )
        for item in attachments
    ]
    lines = [
        f"## Message {index + 1}: {message.get('Subject', '(no subject)')}",
        "",
        f"- From: {_addresses(message, 'from')}",
        f"- To: {_addresses(message, 'to')}",
        f"- Cc: {_addresses(message, 'cc')}",
        f"- Date: {message.get('Date', '')}",
        f"- Message-ID: {message.get('Message-ID', '')}",
        "",
        body,
        "",
    ]
    if attachments:
        lines.extend(
            [
                "### Attachments",
                *[
                    f"- {item.filename} ({item.content_type}, {len(item.body)} bytes)"
                    for item in attachments
                ],
                "",
            ]
        )
    return lines, attachments


def _normalize_msg(body: bytes) -> tuple[list[str], list[EmailAttachment]]:
    try:
        import extract_msg
    except ImportError as error:
        raise EmailExtractionError(
            "email_msg_dependency_unavailable",
            "Outlook MSG requires the 'legacy' optional dependency",
        ) from error
    with tempfile.TemporaryDirectory(prefix="eag-msg-") as directory:
        source = Path(directory) / "source.msg"
        source.write_bytes(body)
        try:
            message = extract_msg.openMsg(str(source))
            html_body = getattr(message, "htmlBody", None)
            body_text = getattr(message, "body", None) or (
                _html_text(html_body) if html_body else ""
            )
            lines = [
                f"## Message 1: {getattr(message, 'subject', '') or '(no subject)'}",
                "",
                f"- From: {getattr(message, 'sender', '') or ''}",
                f"- To: {getattr(message, 'to', '') or ''}",
                f"- Cc: {getattr(message, 'cc', '') or ''}",
                f"- Date: {getattr(message, 'date', '') or ''}",
                "",
                str(body_text),
                "",
            ]
            attachments: list[EmailAttachment] = []
            for index, attachment in enumerate(
                getattr(message, "attachments", []) or []
            ):
                attachment_body = getattr(attachment, "data", b"")
                if not isinstance(attachment_body, bytes):
                    continue
                name = (
                    getattr(attachment, "longFilename", None)
                    or getattr(attachment, "shortFilename", None)
                    or f"attachment-{index + 1}"
                )
                attachments.append(
                    EmailAttachment(
                        filename=str(name),
                        content_type=(
                            getattr(attachment, "mimetype", None)
                            or mimetypes.guess_type(str(name))[0]
                            or "application/octet-stream"
                        ),
                        body=attachment_body,
                        message_index=0,
                    )
                )
        except Exception as error:
            raise EmailExtractionError("email_msg_parse_failed", str(error)) from error
        finally:
            close = getattr(locals().get("message"), "close", None)
            if callable(close):
                close()
    return lines, attachments


def normalize_email_document(
    body: bytes,
    content_type: str,
    *,
    filename: str,
    maximum_messages: int = 10_000,
    maximum_attachments: int = 2_000,
) -> EmailDocument:
    kind = detect_email_kind(body, content_type, filename=filename)
    if kind is None:
        raise EmailExtractionError("not_email", "input is not EML, MBOX, or MSG")
    lines = ["# Email archive", ""]
    attachments: list[EmailAttachment] = []
    warnings: list[str] = []
    if kind == "msg":
        msg_lines, msg_attachments = _normalize_msg(body)
        lines.extend(msg_lines)
        attachments.extend(msg_attachments)
        message_count = 1
    elif kind == "eml":
        try:
            message = BytesParser(policy=policy.default).parsebytes(body)
        except Exception as error:
            raise EmailExtractionError("email_parse_failed", str(error)) from error
        msg_lines, msg_attachments = _render_message(message, 0)
        lines.extend(msg_lines)
        attachments.extend(msg_attachments)
        message_count = 1
    else:
        with tempfile.TemporaryDirectory(prefix="eag-mbox-") as directory:
            source = Path(directory) / "source.mbox"
            source.write_bytes(body)
            box = mailbox.mbox(source, create=False)
            message_count = 0
            try:
                for index, message in enumerate(box):
                    if index >= maximum_messages:
                        warnings.append("email_message_limit_reached")
                        break
                    msg_lines, msg_attachments = _render_message(message, index)
                    lines.extend(msg_lines)
                    attachments.extend(msg_attachments)
                    message_count += 1
            finally:
                box.close()
    if len(attachments) > maximum_attachments:
        attachments = attachments[:maximum_attachments]
        warnings.append("email_attachment_limit_reached")
    return EmailDocument(
        kind=kind,
        markdown=("\n".join(lines) + "\n").encode(),
        message_count=message_count,
        attachments=tuple(attachments),
        warnings=tuple(warnings),
    )
