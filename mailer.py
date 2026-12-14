"""Email over the SMTP account in .env (SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, MAIL_FROM)."""
from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def env():
    """Settings from the environment, then .env (values may be quoted). Never printed."""
    values = dict(os.environ)
    path = ROOT / '.env'
    if path.exists():
        for line in path.read_text().splitlines():
            if '=' in line and not line.strip().startswith('#'):
                key, value = line.split('=', 1)
                values.setdefault(key.strip(), value.strip().strip('"\''))
    return values


def configured():
    return bool(env().get('SMTP_HOST'))


def send(to, subject, body):
    """Send one plain-text email. Raises OSError or smtplib.SMTPException on failure."""
    settings = env()
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = settings.get('MAIL_FROM') or settings.get('SMTP_USER')
    message['To'] = to
    message.set_content(body)
    with smtplib.SMTP(settings['SMTP_HOST'], int(settings.get('SMTP_PORT') or 587), timeout=30) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if settings.get('SMTP_USER'):
            smtp.login(settings['SMTP_USER'], settings.get('SMTP_PASSWORD', ''))
        smtp.send_message(message)
