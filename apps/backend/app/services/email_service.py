"""Configurable transactional email service for account recovery.

Supports:
- smtp (stdlib smtplib, TLS/SSL verified; compatible with Mailpit in dev)
- resend (HTTPS API via existing httpx dependency)
- console (local development only; logs recovery link ONLY when DEV_LOG_RECOVERY_LINKS=true)
- disabled (non-production only)

Never logs SMTP passwords, API keys, or recovery tokens in error messages.
"""

from email.message import EmailMessage
from email.utils import formataddr
import smtplib
import socket
import ssl
import sys

import httpx

from app.core.config import is_local_dev_environment, is_local_smtp_host, settings
from app.core.logging import get_logger

logger = get_logger(__name__)

RESEND_API_URL = "https://api.resend.com/emails"


class EmailDeliveryError(RuntimeError):
    """Raised when an account-recovery email cannot be delivered.

    `definite` is True only when the provider definitely rejected or never sent
    the email (e.g., configuration error, disabled provider, HTTP 4xx rejection,
    or SMTP refusal before message data is accepted). When `definite` is False,
    delivery is uncertain and callers must retain the recovery token until expiry
    or consumption.
    """

    def __init__(self, message: str, *, definite: bool = False):
        super().__init__(message)
        self.definite = definite


def _is_production() -> bool:
    return (settings.ENVIRONMENT or "").strip().lower() in ("production", "prod")


def _build_recovery_email_text(
    reset_url: str,
    expire_minutes: int,
    *,
    include_google_recovery: bool = False,
) -> str:
    action_text = (
        "to reset your password or verify and link your Google account:"
        if include_google_recovery
        else "to reset your password:"
    )
    return (
        "We received a request to recover access to your DocMind AI account.\n\n"
        f"Use this link within {expire_minutes} minutes {action_text}\n\n"
        f"{reset_url}\n\n"
        "If you did not request this, you can safely ignore this email."
    )


def _send_via_smtp(to_email: str, subject: str, body_text: str) -> None:
    host = (settings.SMTP_HOST or "").strip()
    if host.startswith("[") and host.endswith("]"):
        # smtplib expects bare IPv6 literals without RFC 3986 brackets
        host = host[1:-1]
    from_address = (settings.EMAIL_FROM_ADDRESS or "").strip()
    if not host or not from_address:
        raise EmailDeliveryError("SMTP email delivery is not configured.", definite=True)

    use_tls_or_ssl = bool(settings.SMTP_USE_TLS or settings.SMTP_USE_SSL)
    if not use_tls_or_ssl and (_is_production() or not is_local_smtp_host(host)):
        raise EmailDeliveryError(
            "Refusing plaintext SMTP connection: enable SMTP_USE_TLS or SMTP_USE_SSL "
            "for non-local SMTP hosts (and always in production).",
            definite=True,
        )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((settings.EMAIL_FROM_NAME, from_address))
    msg["To"] = to_email
    msg.set_content(body_text)

    timeout = settings.SMTP_TIMEOUT_SECONDS
    tls_context = ssl.create_default_context()

    try:
        if settings.SMTP_USE_SSL:
            with smtplib.SMTP_SSL(host, settings.SMTP_PORT, timeout=timeout, context=tls_context) as server:
                if settings.SMTP_USERNAME:
                    server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, settings.SMTP_PORT, timeout=timeout) as server:
                server.ehlo()
                if settings.SMTP_USE_TLS:
                    server.starttls(context=tls_context)
                    server.ehlo()
                if settings.SMTP_USERNAME:
                    server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
                server.send_message(msg)
    except (
        smtplib.SMTPAuthenticationError,
        smtplib.SMTPRecipientsRefused,
        smtplib.SMTPSenderRefused,
        smtplib.SMTPHeloError,
        smtplib.SMTPConnectError,
        ConnectionRefusedError,
        socket.gaierror,
    ) as err:
        # Provider definitely refused or connection failed before message submission
        raise EmailDeliveryError(
            f"SMTP delivery failed ({type(err).__name__}).", definite=True
        ) from None
    except Exception as err:
        # Delivery outcome is uncertain (e.g., timeout or disconnect after DATA); retain token.
        # Never propagate raw exception text that could echo credentials or message payloads.
        raise EmailDeliveryError(
            f"SMTP delivery failed ({type(err).__name__}).", definite=False
        ) from None


def _send_via_resend(to_email: str, subject: str, body_text: str) -> None:
    api_key = (settings.RESEND_API_KEY or "").strip()
    from_address = (settings.EMAIL_FROM_ADDRESS or "").strip()
    if not api_key or not from_address:
        raise EmailDeliveryError("Resend email delivery is not configured.", definite=True)

    payload = {
        "from": formataddr((settings.EMAIL_FROM_NAME, from_address)),
        "to": [to_email],
        "subject": subject,
        "text": body_text,
    }
    try:
        response = httpx.post(
            RESEND_API_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=10.0,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as err:
        raise EmailDeliveryError(
            f"Resend delivery failed ({type(err).__name__}).", definite=True
        ) from None
    except Exception as err:
        raise EmailDeliveryError(
            f"Resend delivery failed ({type(err).__name__}).", definite=False
        ) from None

    if response.status_code < 200 or response.status_code >= 300:
        definite_rejection = 400 <= response.status_code < 500 and response.status_code != 408
        raise EmailDeliveryError(
            f"Resend API rejected email (HTTP {response.status_code}).",
            definite=definite_rejection,
        )


def _send_via_console(to_email: str, subject: str, reset_url: str) -> None:
    if not is_local_dev_environment(settings):
        raise EmailDeliveryError(
            "Console email provider is permitted only in local development.",
            definite=True,
        )
    if settings.DEV_LOG_RECOVERY_LINKS:
        # Print only to local stdout (never through rotating log files / app.log)
        sys.stdout.write(
            f"[EmailService:console][DEV ONLY] Recovery link for local development: {reset_url}\n"
        )
        sys.stdout.flush()
        logger.info("[EmailService:console] Recovery email dispatched to local dev console (token omitted from logs).")
    else:
        logger.info("[EmailService:console] Recovery email generated (link hidden; set DEV_LOG_RECOVERY_LINKS=true in dev to display).")


class EmailService:
    """Dispatches account-recovery emails using the configured provider."""

    @staticmethod
    def send_recovery_email(
        to_email: str,
        reset_url: str,
        *,
        include_google_recovery: bool = False,
    ) -> None:
        provider = (settings.EMAIL_PROVIDER or "").strip().lower()
        subject = "Recover your DocMind AI account"
        body_text = _build_recovery_email_text(
            reset_url,
            settings.RECOVERY_TOKEN_EXPIRE_MINUTES,
            include_google_recovery=include_google_recovery,
        )

        if provider == "smtp":
            _send_via_smtp(to_email, subject, body_text)
        elif provider == "resend":
            _send_via_resend(to_email, subject, body_text)
        elif provider == "console":
            _send_via_console(to_email, subject, reset_url)
        elif provider == "disabled":
            raise EmailDeliveryError("Email delivery provider is disabled.", definite=True)
        else:
            raise EmailDeliveryError("Unsupported email delivery provider.", definite=True)


email_service = EmailService()
