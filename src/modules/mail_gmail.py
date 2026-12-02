import json
import logging
import os
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from email.mime.text import MIMEText
from pathlib import Path


JST = timezone(timedelta(hours=9), "JST")
MAX_RETRIES = 3
RETRY_INTERVAL_SECONDS = 10


ROOT = Path(__file__).resolve().parent.parent
# When main.py runs a schedule slot marked "defer_mail" (the 21:30 night
# collection), it sets MAIL_DEFER=1 and every send_html_mail call is queued
# here instead of sent. night_digest_mail (22:00) sends them as one mail.
DEFER_ENV = "MAIL_DEFER"
PENDING_PATH = ROOT / "state" / "mail_digest_pending.json"


def load_pending() -> list[dict]:
    if not PENDING_PATH.exists():
        return []
    try:
        data = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        logging.warning("[mail_gmail] pending mail file is invalid JSON; starting over: %s", PENDING_PATH)
        return []


def save_pending(items: list[dict]) -> None:
    PENDING_PATH.parent.mkdir(exist_ok=True)
    tmp = PENDING_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(PENDING_PATH)


def _queue_mail(subject: str, html_body: str, attachments: list[tuple[str, str]] | None) -> None:
    items = load_pending()
    items.append({
        "queued_at": datetime.now(JST).isoformat(),
        "subject": subject,
        "html_body": html_body,
        "attachments": [list(a) for a in attachments or []],
    })
    save_pending(items)
    logging.info("[mail_gmail] deferred to night digest: %s", subject)


def send_html_mail(gmail_address: str, app_password: str, mail_to: str, subject: str, html_body: str,
                   attachments: list[tuple[str, str]] | None = None) -> None:
    """attachments: [(file name, UTF-8 text)], attached as files."""
    if os.getenv(DEFER_ENV) == "1":
        _queue_mail(subject, html_body, attachments)
        return
    message = MIMEMultipart("mixed" if attachments else "alternative")
    message["Subject"] = subject
    message["From"] = gmail_address
    message["To"] = mail_to
    message.attach(MIMEText(html_body, "html", "utf-8"))
    for name, text in attachments or []:
        part = MIMEApplication(text.encode("utf-8"), "octet-stream")
        part.add_header("Content-Disposition", "attachment", filename=name)
        message.attach(part)

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
                server.login(gmail_address, app_password)
                server.sendmail(gmail_address, [mail_to], message.as_string())
            logging.info("[mail_gmail] sent to %s", mail_to)
            return
        except Exception as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                logging.warning("[mail_gmail] retry %s/%s: %s", attempt, MAX_RETRIES, exc)
                time.sleep(RETRY_INTERVAL_SECONDS)

    raise RuntimeError(f"Failed to send email after {MAX_RETRIES} attempts: {last_error}")


def run(root: Path) -> None:
    gmail_address = os.getenv("GMAIL_ADDRESS")
    app_password = os.getenv("GMAIL_APP_PASSWORD")
    mail_to = os.getenv("MAIL_TO")
    missing = [
        key
        for key, value in {
            "GMAIL_ADDRESS": gmail_address,
            "GMAIL_APP_PASSWORD": app_password,
            "MAIL_TO": mail_to,
        }.items()
        if not value
    ]
    if missing:
        raise ValueError(f"Missing Gmail settings: {', '.join(missing)}")

    report_path = root / "output" / "report.html"
    if not report_path.exists():
        raise FileNotFoundError(f"Report does not exist: {report_path}")

    html_body = report_path.read_text(encoding="utf-8")
    now = datetime.now(JST)
    subject = f"{now.strftime('%Y-%m-%d')} morning report"
    send_html_mail(gmail_address, app_password, mail_to, subject, html_body)
