from email.message import EmailMessage
import mailbox
from pathlib import Path
import tempfile

from trusted_researcher.acquisition.email_documents import (
    detect_email_kind,
    normalize_email_document,
)


def test_email_kind_sniffing_handles_arbitrary_binary_payload() -> None:
    assert detect_email_kind(b"%PDF-1.7\nbinary\xffpayload", "application/octet-stream") is None


def test_eml_body_headers_and_attachment_are_extracted() -> None:
    message = EmailMessage()
    message["From"] = "analyst@example.com"
    message["To"] = "team@example.com"
    message["Subject"] = "Quarterly evidence"
    message["Message-ID"] = "<fixture@example.com>"
    message.set_content("Revenue increased by 12 percent.")
    message.add_attachment(
        b"metric,value\nrevenue,112\n",
        maintype="text",
        subtype="csv",
        filename="figures.csv",
    )
    body = message.as_bytes()

    assert detect_email_kind(body, "message/rfc822", filename="sample.eml") == "eml"
    result = normalize_email_document(
        body,
        "message/rfc822",
        filename="sample.eml",
    )

    markdown = result.markdown.decode()
    assert "Quarterly evidence" in markdown
    assert "Revenue increased by 12 percent." in markdown
    assert result.message_count == 1
    assert len(result.attachments) == 1
    assert result.attachments[0].filename == "figures.csv"
    assert b"revenue,112" in result.attachments[0].body


def test_mbox_multiple_messages_are_normalized() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "sample.mbox"
        box = mailbox.mbox(path)
        try:
            for subject in ("First", "Second"):
                message = EmailMessage()
                message["From"] = "source@example.com"
                message["To"] = "reader@example.com"
                message["Subject"] = subject
                message.set_content(f"{subject} body")
                box.add(message)
            box.flush()
        finally:
            box.close()
        body = path.read_bytes()

    result = normalize_email_document(
        body,
        "application/mbox",
        filename="sample.mbox",
    )
    assert result.message_count == 2
    assert "First body" in result.markdown.decode()
    assert "Second body" in result.markdown.decode()
