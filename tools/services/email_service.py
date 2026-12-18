import re
from typing import Any, Dict, List, Optional, Union
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from core.logger import app_logger, email_log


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
    def get_available_senders(cls) -> Dict[str, str]:
        """Return configured outbound sender email addresses keyed by role."""
        return {
            "hello": getattr(settings, 'BRAVO_HELLO_EMAIL', 'hello.cutomaitools@bodhixtech.in'),
            "support": getattr(settings, 'BRAVO_SUPPORT_EMAIL', 'support.cutomaitools@bodhixtech.in'),
            "info": getattr(settings, 'BRAVO_INFO_EMAIL', 'info.cutomaitools@bodhixtech.in'),
        }

    @classmethod
    def get_sender_ids_payload(cls) -> Dict[str, Any]:
        """Return sender IDs and context guidance for GraphEngine state and LLM planner."""
        senders = cls.get_available_senders()
        return {
            "hello_email": {
                "email": senders["hello"],
                "use_for": "Welcome, onboarding, greetings, invitations",
            },
            "support_email": {
                "email": senders["support"],
                "use_for": "Support, alerts, errors, troubleshooting, action required",
            },
            "info_email": {
                "email": senders["info"],
                "use_for": "Updates, summaries, reports, general informational notices (default)",
            },
            "default_sender": senders["info"],
        }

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
            app_logger.blueError("Could not construct Brevo SMTP connection; using default connection")
            app_logger.redError("Brevo SMTP connection setup error", exc=exc)
            email_log.exception(exc, "Could not construct Brevo SMTP connection; using default connection", host=bravo_host, port=bravo_port)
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

        senders = cls.get_available_senders()
        company = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
        sender_by_context = {
            "welcome": f"{company} <{senders['hello']}>",
            "hello": f"{company} <{senders['hello']}>",
            "support": f"{company} Support <{senders['support']}>",
            "info": f"{company} Info <{senders['info']}>",
        }
        eff_context = context or "info"
        eff_from_email = (
            (from_email or "").strip()
            or (sender_by_context.get(str(context).lower().strip()) if context else None)
            or f"{company} Info <{senders['info']}>"
        )

        app_logger.blueInfo("Dispatching email via Brevo SMTP (Context: '%s')", eff_context)
        app_logger.redInfo(
            "SMTP dispatch from '%s' to %s | Subject: '%s'",
            eff_from_email,
            recipients,
            subject,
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
                        app_logger.blueError("Email attachment file not found")
                        app_logger.redInfo("Missing email attachment file path: %s", file_path)
                        email_log.warning("Email attachment file not found", context=eff_context, from_email=eff_from_email)

            msg.send()
            app_logger.blueInfo("Email delivered successfully via Brevo SMTP")
            app_logger.redInfo("Email delivered to %s from %s (Subject: '%s')", recipients, eff_from_email, subject)
            email_log.info(
                "Email delivered successfully via Brevo SMTP",
                context=eff_context,
                from_email=eff_from_email,
                recipient_count=len(recipients),
                subject=subject,
            )

            return {
                "status": "success",
                "recipients": recipients,
                "from_email": eff_from_email,
                "context": eff_context,
                "subject": subject,
            }

        except Exception as exc:
            app_logger.blueError("Brevo SMTP email dispatch failed: %s", exc)
            app_logger.redError("Failed to deliver email to %s", recipients, exc=exc)
            email_log.exception(
                exc,
                "Brevo SMTP email dispatch failed",
                context=eff_context,
                from_email=eff_from_email,
                recipient_count=len(recipients),
                subject=subject,
            )
            if not fail_silently:
                raise
            return {
                "status": "failed",
                "error": str(exc),
                "recipients": recipients,
                "from_email": eff_from_email,
            }

