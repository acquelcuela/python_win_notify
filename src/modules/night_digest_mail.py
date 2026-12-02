"""22:00 night digest: sends every mail queued by the 21:30 collection slot
(see mail_gmail.DEFER_ENV / "defer_mail" in config.json batch_schedule) as a
single mail.

Order: items that look like a problem first (and the subject gets 【要確認】),
then the rest from shortest to longest, so the small status reports stay at
the top and the long lists (flea market, sumo news) come last - Gmail clips
very long mails, and that way only the tail of the long lists gets folded.

On a send failure the queue is kept, so the next night's digest includes it.
"""
import html
import logging
import os
import re
from datetime import datetime
from pathlib import Path

from modules.mail_gmail import DEFER_ENV, JST, load_pending, save_pending, send_html_mail


ALERT_SUBJECT_WORDS = ["NG", "⚠", "失敗", "要確認", "エラー"]
ALERT_BODY_WORDS = ["見つかりませんでした", "取得に失敗", "読み取れませんでした", "自動復旧失敗"]

_BODY_RE = re.compile(r"<body[^>]*>(.*)</body>", re.IGNORECASE | re.DOTALL)


def _is_alert(item: dict) -> bool:
    subject = item.get("subject", "")
    body = item.get("html_body", "")
    return any(w in subject for w in ALERT_SUBJECT_WORDS) or any(w in body for w in ALERT_BODY_WORDS)


def _inner_body(html_body: str) -> str:
    match = _BODY_RE.search(html_body)
    return match.group(1) if match else html_body


def _build(items: list[dict], now: datetime) -> tuple[str, str]:
    alerts = [i for i in items if _is_alert(i)]
    normal = sorted((i for i in items if not _is_alert(i)), key=lambda i: len(i.get("html_body", "")))
    ordered = alerts + normal
    today = now.strftime("%Y-%m-%d")

    toc = []
    sections = []
    for n, item in enumerate(ordered, 1):
        subject = html.escape(item.get("subject", ""))
        mark = '<span style="color:#b91c1c;font-weight:bold;">【要確認】</span>' if item in alerts else ""
        queued = str(item.get("queued_at", ""))
        late = "" if queued.startswith(today) else f'<span style="color:#6b7280;">(前回分 {html.escape(queued[:16])})</span>'
        toc.append(f'<li>{mark}<a href="#s{n}">{subject}</a> {late}</li>')
        border = "#b91c1c" if item in alerts else "#cbd5e1"
        sections.append(
            f'<div id="s{n}" style="margin-top:20px;padding-top:8px;border-top:3px solid {border};">'
            f'<div style="color:#6b7280;font-size:12px;">{n}. {mark}{subject} {late}</div>'
            f'{_inner_body(item.get("html_body", ""))}'
            "</div>"
        )

    body = f"""
    <html>
      <body style="font-family:'Hiragino Sans','Yu Gothic',sans-serif;color:#0f172a;">
        <h2>夜のまとめ {today}</h2>
        <div style="color:#6b7280;font-size:12px;">{now.strftime('%H:%M')} JST / {len(ordered)}件</div>
        <ol style="margin-top:8px;">{''.join(toc)}</ol>
        {''.join(sections)}
      </body>
    </html>
    """
    prefix = "【要確認】" if alerts else ""
    subject = f"{prefix}夜のまとめ {today}（{len(ordered)}件）"
    return subject, body


def run(root: Path) -> None:
    if os.getenv(DEFER_ENV) == "1":
        logging.warning("[night_digest_mail] skipped: running inside a defer_mail slot")
        return
    items = load_pending()
    if not items:
        logging.info("[night_digest_mail] skipped: nothing queued")
        return

    gmail_address = os.getenv("GMAIL_ADDRESS", "").strip()
    app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    mail_to = os.getenv("MAIL_TO", "").strip()
    if not (gmail_address and app_password and mail_to):
        logging.warning("[night_digest_mail] mail skipped: missing Gmail settings (queue kept)")
        return

    now = datetime.now(JST)
    subject, body = _build(items, now)
    attachments = [tuple(a) for i in items for a in i.get("attachments") or []]
    send_html_mail(gmail_address, app_password, mail_to, subject, body, attachments=attachments or None)
    # Only drop what was sent; anything queued meanwhile stays for next time.
    sent_keys = {(s.get("queued_at"), s.get("subject")) for s in items}
    remaining = [i for i in load_pending() if (i.get("queued_at"), i.get("subject")) not in sent_keys]
    save_pending(remaining)
    logging.info("[night_digest_mail] sent: %s", subject)
