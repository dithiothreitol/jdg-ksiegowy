"""Wysylka faktury mailem (SMTP). TLS/STARTTLS obowiazkowe.

Dla Gmail — trzeba uzyc 'hasla dla aplikacji' (App Password),
nie glownego hasla konta. https://support.google.com/accounts/answer/185833
"""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

from jdg_ksiegowy.config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SendResult:
    success: bool
    to: str
    subject: str
    error: str | None = None
    accepted: list[str] = field(default_factory=list)
    refused: dict[str, int] = field(default_factory=dict)
    uncertain: bool = False


DEFAULT_SUBJECT = "Faktura {number}"
DEFAULT_BODY = """Dzień dobry,

W załączeniu przesyłam fakturę {number} na kwotę {gross} PLN brutto,
z terminem płatności {due}.

Pozdrawiam,
{seller_name}
"""


def send_invoice_email(
    to: str,
    pdf_path: Path,
    invoice_number: str,
    gross_amount: str,
    payment_due: str,
    subject: str | None = None,
    body: str | None = None,
    cc: list[str] | None = None,
    *,
    pdf_bytes: bytes | None = None,
) -> SendResult:
    """Wyslij fakture PDF przez SMTP skonfigurowany w settings.smtp."""
    smtp = settings.smtp
    if not smtp.is_configured():
        return SendResult(
            success=False,
            to=to,
            subject=subject or "",
            error="SMTP nie skonfigurowany — ustaw SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD w .env",
        )
    if pdf_bytes is None and not pdf_path.exists():
        return SendResult(success=False, to=to, subject="", error=f"PDF nie istnieje: {pdf_path}")

    msg = EmailMessage()
    msg["From"] = smtp.from_addr or smtp.username
    msg["To"] = to
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = (subject or DEFAULT_SUBJECT).format(number=invoice_number)
    msg.set_content(
        (body or DEFAULT_BODY).format(
            number=invoice_number,
            gross=gross_amount,
            due=payment_due,
            seller_name=settings.seller.name,
        )
    )
    msg.add_attachment(
        pdf_bytes if pdf_bytes is not None else pdf_path.read_bytes(),
        maintype="application",
        subtype="pdf",
        filename=pdf_path.name,
    )

    recipients = list(dict.fromkeys([to, *(cc or [])]))
    sending = False
    response: dict[str, tuple[int, bytes]] | None = None
    try:
        connection = smtplib.SMTP_SSL if smtp.use_ssl else smtplib.SMTP
        with connection(smtp.host, smtp.port, timeout=smtp.timeout) as server:
            if not smtp.use_ssl:
                server.ehlo()
                server.starttls()
                server.ehlo()
            server.login(smtp.username, smtp.password)
            sending = True
            response = server.send_message(msg, to_addrs=recipients)
    except smtplib.SMTPRecipientsRefused as exc:
        response = exc.recipients
    except (smtplib.SMTPException, OSError) as e:
        # Błąd zamknięcia sesji nie zmienia odpowiedzi otrzymanej po DATA.
        if response is None:
            return SendResult(
                success=False,
                to=to,
                subject=msg["Subject"],
                error=str(e),
                uncertain=sending
                and not isinstance(e, (smtplib.SMTPDataError, smtplib.SMTPSenderRefused)),
            )
        logger.warning("Błąd zamknięcia sesji po przyjęciu wiadomości przez SMTP")

    refused = {address: code for address, (code, _) in response.items()}
    return SendResult(
        success=not refused,
        to=to,
        subject=msg["Subject"],
        accepted=[address for address in recipients if address not in refused],
        refused=refused,
        error=f"Odmowa SMTP: {refused}" if refused else None,
    )
