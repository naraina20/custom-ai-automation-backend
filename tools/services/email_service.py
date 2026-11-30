import logging
import re
from typing import Any, Dict, List, Optional, Union
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from tools.services.app_logger import AppLogger

logger = logging.getLogger(__name__)


class EmailService:
    """
    Centralized email delivery engine for BodhixTech.
    Utilizes Brevo (Bravo) SMTP as the primary email dispatch channel with intelligent
    sender routing based on communicative context:
      - Welcome / Onboarding / Greetings -> BRAVO_HELLO_EMAIL (hello.cutomaitools@bodhixtech.in)
      - Support / Alerts / Errors / HITL   -> BRAVO_SUPPORT_EMAIL (support.cutomaitools@bodhixtech.in)
      - Updates / Summaries / Reports / Info -> BRAVO_INFO_EMAIL (info.cutomaitools@bodhixtech.in)
    """

    @classmethod
    def get_sender_for_context(cls, context: str = "info") -> str:
        """
        Returns the appropriate sender address formatted as 'Company Name <email>'
        based on the functional context of the message.
        """
        company = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
        ctx = str(context).lower().strip()

        hello_email = getattr(settings, 'BRAVO_HELLO_EMAIL', 'hello.cutomaitools@bodhixtech.in')
        support_email = getattr(settings, 'BRAVO_SUPPORT_EMAIL', 'support.cutomaitools@bodhixtech.in')
        info_email = getattr(settings, 'BRAVO_INFO_EMAIL', 'info.cutomaitools@bodhixtech.in')

        if any(kw in ctx for kw in ['welcome', 'hello', 'onboarding', 'signup', 'greeting', 'invitation']):
            return f"{company} <{hello_email}>"
        elif any(kw in ctx for kw in ['support', 'error', 'alert', 'failure', 'hitl', 'authorization', 'warning', 'reauth']):
            return f"{company} Support <{support_email}>"
        else:
            return f"{company} Info <{info_email}>"

    @classmethod
    def detect_context(cls, subject: str = "", body: str = "") -> str:
        """
        Heuristically determines email context ('welcome', 'support', 'info') from subject and body text.
        """
        text = f"{subject} {body}".lower()
        if any(kw in text for kw in ['welcome', 'getting started', 'hello', 'onboarding', 'account created', 'new member']):
            return 'welcome'
        if any(kw in text for kw in ['error', 'failed', 'failure', 'alert', 'action authorization', 'approval required', 're-authentication', 'warning', 'exception']):
            return 'support'
        return 'info'

    @classmethod
    def get_smtp_connection(cls, fail_silently: bool = False):
        """
        Instantiates a dedicated SMTP connection using the Brevo (Bravo) relay configuration.
        Falls back to default Django email backend settings if Brevo credentials are not present.
        """
        bravo_host = getattr(settings, 'BRAVO_HOST', None) or getattr(settings, 'EMAIL_HOST', 'smtp-relay.brevo.com')
        bravo_port = getattr(settings, 'BRAVO_PORT', None) or getattr(settings, 'EMAIL_PORT', 587)
        bravo_user = getattr(settings, 'BRAVO_USER', None) or getattr(settings, 'EMAIL_HOST_USER', '')
        bravo_pass = getattr(settings, 'BRAVO_PASS', None) or getattr(settings, 'EMAIL_HOST_PASSWORD', '')

        try:
            return get_connection(
                backend='django.core.mail.backends.smtp.EmailBackend',
                host=bravo_host,
                port=bravo_port,
                username=bravo_user,
                password=bravo_pass,
                use_tls=True,
                fail_silently=fail_silently,
                timeout=15,
            )
        except Exception as exc:
            logger.warning("Could not construct Brevo SMTP connection: %s. Using default connection.", exc)
            return get_connection(fail_silently=fail_silently)

    @classmethod
    def send_email(
        cls,
        subject: str,
        message: str,
        recipient_list: Union[str, List[str]],
        html_message: Optional[str] = None,
        from_email: Optional[str] = None,
        context: Optional[str] = None,
        attachments: Optional[List[str]] = None,
        fail_silently: bool = False,
    ) -> Dict[str, Any]:
        """
        Dispatches email via Brevo SMTP as the primary engine.
        Automatically assigns from_email based on the specified or detected context.
        """
        if isinstance(recipient_list, str):
            recipients = [recipient_list]
        else:
            recipients = list(recipient_list)
        recipients = [r.strip() for r in recipients if r and str(r).strip()]

        if not recipients:
            raise ValueError("Recipient email list cannot be empty.")

        # Determine functional context and sender
        eff_context = context or cls.detect_context(subject, message)
        eff_from_email = from_email or cls.get_sender_for_context(eff_context)

        AppLogger.debug(
            "EmailService",
            f"Dispatching email via Brevo SMTP [Context: '{eff_context}'] from '{eff_from_email}' to {recipients} | Subject: '{subject}'"
        )

        connection = cls.get_smtp_connection(fail_silently=fail_silently)

        try:
            plain_text = message or (re.sub(r'<[^<]+?>', '', html_message or "").strip())
            msg = EmailMultiAlternatives(
                subject=subject,
                body=plain_text,
                from_email=eff_from_email,
                to=recipients,
                connection=connection,
            )

            if html_message:
                msg.attach_alternative(html_message, "text/html")

            # Attach files if provided
            if attachments:
                import os
                for file_path in attachments:
                    if file_path and os.path.exists(file_path):
                        msg.attach_file(file_path)
                    else:
                        logger.warning("Attachment file does not exist: %s", file_path)

            msg.send(fail_silently=fail_silently)
            logger.info("Email delivered successfully to %s from %s (Subject: '%s')", recipients, eff_from_email, subject)
            AppLogger.debug("EmailService", f"SUCCESS! Email delivered to {recipients} from {eff_from_email}")

            return {
                "status": "success",
                "recipients": recipients,
                "from_email": eff_from_email,
                "context": eff_context,
                "subject": subject,
            }

        except Exception as exc:
            logger.error("Brevo SMTP email dispatch failed: %s", exc, exc_info=True)
            AppLogger.error("EmailService", f"Failed to deliver email to {recipients}: {exc}", exc=exc)
            if not fail_silently:
                raise
            return {
                "status": "failed",
                "error": str(exc),
                "recipients": recipients,
                "from_email": eff_from_email,
            }

