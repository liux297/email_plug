import base64
import email
import imaplib
import io
import logging
import os
import re
import ssl
from collections.abc import Generator
from datetime import datetime
from email.header import decode_header
from html import unescape
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

logger = logging.getLogger(__name__)


def decode_header_value(value: str) -> str:
    if not value:
        return ""
    decoded = ""
    try:
        for part, charset in decode_header(value):
            if isinstance(part, bytes):
                decoded += part.decode(charset or "utf-8", errors="replace")
            else:
                decoded += part
    except Exception:
        decoded = value
    return decoded


def html_to_plain_text(html: str) -> str:
    text = re.sub(r'<(style|script)[^>]*>.*?</\1>', '', html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<(br|/p|/div|/li|/tr|/h[1-6])[^>]*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = unescape(text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def safe_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', name).strip(' .')
    return name[:80] or 'email'


def email_bodies(msg: email.message.Message) -> tuple[str, str]:
    plain = ""
    html_body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if "attachment" in str(part.get("Content-Disposition", "")):
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if part.get_content_type() == "text/plain" and not plain:
                plain = text
            elif part.get_content_type() == "text/html" and not html_body:
                html_body = text
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/plain":
                plain = text
            elif msg.get_content_type() == "text/html":
                html_body = text
    return plain or html_to_plain_text(html_body), html_body


def attachment_list(msg: email.message.Message) -> list[dict]:
    items = []
    for part in msg.walk():
        filename = part.get_filename()
        if not filename:
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        items.append({
            "filename": decode_header_value(filename),
            "content_type": part.get_content_type(),
            "size": len(payload),
        })
    return items


def prepare_email_html(html_body: str, plain_body: str) -> str:
    if not html_body:
        paragraphs = "".join(
            f"<p>{unescape(line).replace('<', '&lt;').replace('>', '&gt;')}</p>"
            for line in (plain_body or "").splitlines()
        )
        return f"<html><head><meta charset='utf-8'></head><body>{paragraphs}</body></html>"

    html_body = re.sub(r'<script[^>]*>.*?</script>', '', html_body, flags=re.DOTALL | re.IGNORECASE)
    html_body = re.sub(r'<!--.*?-->', '', html_body, flags=re.DOTALL)
    html_body = re.sub(r'\bfont-family\s*:\s*[^;}\"]+', '', html_body, flags=re.IGNORECASE)
    html_body = re.sub(r'<meta[^>]*>', '', html_body, flags=re.IGNORECASE)
    if '<html' not in html_body.lower():
        html_body = f"<html><head><meta charset='utf-8'></head><body>{html_body}</body></html>"
    return html_body


def content_body(html: str) -> str:
    match = re.search(r'<body[^>]*>(.*?)</body>', html, flags=re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else html


def build_pdf(
    msg: email.message.Message,
    subject: str,
    body: str,
    html_body: str,
    attachments: list[dict],
) -> bytes:
    from xhtml2pdf import pisa
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))

    def escape(text: str) -> str:
        return unescape(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    headers = "".join(
        f"<div class='field'><span class='label'>{label}:</span> {escape(decode_header_value(msg.get(key, '')))}</div>"
        for label, key in (("From", "From"), ("To", "To"), ("CC", "Cc"), ("Date", "Date"))
        if msg.get(key)
    )
    attachment_rows = "".join(
        f"<tr><td>{escape(att['filename'])}</td><td>{escape(att['content_type'])}</td><td>{format_size(att['size'])}</td></tr>"
        for att in attachments
    )
    attachment_section = (
        "<div class='section'>Attachments</div>"
        "<table class='attachments'><thead><tr><th>Filename</th><th>Type</th><th>Size</th></tr></thead>"
        f"<tbody>{attachment_rows}</tbody></table>"
    ) if attachments else ""

    content = prepare_email_html(html_body, body)
    # 在原有邮件 HTML 外包裹头部信息，正文样式（颜色/字号/表格/加粗等）原样保留
    wrapped = f"""<html><head><meta charset='utf-8'>
<style>
@page {{ size: A4; margin: 16mm; }}
* {{ font-family: 'STSong-Light'; }}
body {{ font-size: 10pt; color: #222; }}
.email-header {{ border: 1px solid #c9d6e5; background: #f4f7fb; padding: 10px; margin-bottom: 14px; }}
.email-header .subject {{ font-size: 15pt; font-weight: bold; margin-bottom: 6px; }}
.email-header .label {{ color: #555; font-weight: bold; }}
.email-header .field {{ margin-top: 2px; }}
.section {{ font-size: 11pt; font-weight: bold; margin: 14px 0 6px; color: #333; }}
table.attachments {{ border-collapse: collapse; width: 100%; }}
table.attachments td, table.attachments th {{ border: 1px solid #ccc; padding: 4px; text-align: left; }}
.email-content {{ margin-top: 8px; }}
</style></head><body>
<div class='email-header'>
  <div class='subject'>{escape(subject or '(no subject)')}</div>
  {headers}
</div>
<div class='email-content'>{content_body(content)}</div>
{attachment_section}
</body></html>"""

    buffer = io.BytesIO()
    result = pisa.pisaDocument(io.StringIO(wrapped), buffer)
    if result.err:
        raise RuntimeError("Failed to render email HTML into PDF")
    logger.info("PDF rendered with original email styles (%s bytes)", buffer.tell())
    return buffer.getvalue()


class ExportEmailTool(Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage]:
        logger.info("========== [Export Email] Tool invoked ==========")

        credentials = self.runtime.credentials or {}
        imap_host = credentials.get("imap_host", "")
        imap_port = int(credentials.get("imap_port", 993))
        imap_encrypt = credentials.get("imap_encrypt_method", "SSL")
        email_account = credentials.get("email_account", "")
        email_password = credentials.get("email_password", "")

        folder = tool_parameters.get("folder", "INBOX") or "INBOX"
        email_id = str(tool_parameters.get("email_id", "") or "").strip()
        export_format = str(tool_parameters.get("format", "eml") or "eml").lower()
        output_format = str(tool_parameters.get("output_format", "url") or "url").lower()

        if not email_id:
            yield self.create_json_message({"status": "error", "message": "email_id is required"})
            return
        if export_format not in {"eml", "pdf"}:
            yield self.create_json_message({
                "status": "error",
                "message": "format must be 'eml' or 'pdf'",
            })
            return

        mail = None
        try:
            if imap_encrypt.upper() == "SSL":
                mail = imaplib.IMAP4_SSL(
                    imap_host,
                    imap_port,
                    ssl_context=ssl.create_default_context(),
                    timeout=120,
                )
            else:
                mail = imaplib.IMAP4(imap_host, imap_port, timeout=120)
                if imap_encrypt.upper() == "TLS":
                    mail.starttls()

            mail.login(email_account, email_password)
            status, _ = mail.select(folder, readonly=True)
            if status != "OK":
                yield self.create_json_message({
                    "status": "error",
                    "message": f"Failed to select folder: {folder}",
                })
                return

            status, msg_data = mail.fetch(email_id.encode(), "(RFC822)")
            if status != "OK" or not msg_data or not isinstance(msg_data[0][1], bytes):
                yield self.create_json_message({
                    "status": "error",
                    "message": f"Failed to fetch email {email_id}",
                })
                return

            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)
            subject = decode_header_value(msg.get("Subject", ""))
            body, html_body = email_bodies(msg)
            attachments = attachment_list(msg)

            if export_format == "eml":
                content = raw_email
                mimetype = "message/rfc822"
                filename = f"{safe_filename(subject)}.eml"
            else:
                content = build_pdf(msg, subject, body, html_body, attachments)
                mimetype = "application/pdf"
                filename = f"{safe_filename(subject)}.pdf"

            result = {
                "status": "success",
                "email_id": email_id,
                "folder": folder,
                "format": export_format,
                "filename": filename,
                "subject": subject,
                "size": len(content),
                "size_human": format_size(len(content)),
                "attachment_count": len(attachments),
            }

            if output_format == "url":
                try:
                    upload_resp = self.session.file.upload(
                        filename=filename,
                        content=content,
                        mimetype=mimetype,
                    )
                    result["upload_file_id"] = upload_resp.id
                    preview_url = upload_resp.preview_url or ""
                    relative_path = ""
                    if preview_url:
                        from urllib.parse import urlparse

                        parsed = urlparse(preview_url)
                        relative_path = parsed.path + ("?" + parsed.query if parsed.query else "")
                    external_base = os.environ.get("FILES_URL") or os.environ.get("CONSOLE_WEB_URL") or ""
                    result["url"] = external_base.rstrip("/") + relative_path if external_base and relative_path else preview_url
                    result["relative_path"] = relative_path
                    result["output_format"] = "url"
                except Exception as exc:
                    logger.warning("Failed to upload exported email: %s, falling back to base64", exc)
                    result["content_base64"] = base64.b64encode(content).decode("utf-8")
                    result["output_format"] = "base64"
            else:
                result["content_base64"] = base64.b64encode(content).decode("utf-8")
                result["output_format"] = "base64"

            logger.info(
                "Exported email %s as %s (%s bytes)",
                email_id,
                export_format,
                len(content),
            )
            yield self.create_json_message(result)

        except Exception as exc:
            logger.error("Export email failed: %s", exc)
            yield self.create_json_message({
                "status": "error",
                "message": f"Failed to export email: {str(exc)}",
            })
        finally:
            if mail:
                try:
                    mail.logout()
                except Exception:
                    pass
