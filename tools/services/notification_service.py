import json
from typing import Any, Dict, Optional
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils import timezone
from core.logger import app_logger, notification_log
from tools.services.email_service import EmailService


class NotificationService:
    """
    Central dispatcher for real-time WebSocket notifications and system email alerts.
    """

    @classmethod
    def _send_user_ws(cls, user_id: str, message_type: str, payload: dict) -> None:
        """
        Safely sends a message to single canonical f'user_{user_id}' channel group.
        Fails silently without raising exceptions if user is offline or not in group.
        """
        if not user_id:
            return
        try:
            channel_layer = get_channel_layer()
            if not channel_layer:
                return
            grp = f"user_{user_id}"
            try:
                async_to_sync(channel_layer.group_send)(
                    grp,
                    {
                        "type": message_type,
                        "payload": payload,
                    }
                )
            except Exception:
                pass
        except Exception as exc:
            app_logger.blueError("Failed to dispatch WebSocket notification: %s", exc)
            app_logger.redError("WebSocket dispatch failed for user %s", user_id, exc=exc)
            notification_log.exception(exc, "Failed to dispatch WebSocket notification", user_id=user_id, message_type=message_type)

    @staticmethod
    def sanitize_error_detail(err: Optional[str], max_len: int = 150) -> str:
        """
        Creates a clean, specific 1-line error summary for notifications and emails,
        stripping raw stack traces and internal DB schemas (which are logged in CriticalErrorLog).
        """
        if not err:
            return ""
        err_str = str(err).strip()
        if "Traceback (most recent call last):" in err_str:
            lines = [l.strip() for l in err_str.splitlines() if l.strip()]
            if lines:
                err_str = lines[-1]
        if "DETAIL:" in err_str:
            err_str = err_str.split("DETAIL:")[0].strip()
        # Clean multiline whitespace
        err_str = " ".join(err_str.split())
        if len(err_str) > max_len:
            err_str = err_str[:max_len - 3] + "..."
        return err_str

    @classmethod
    def broadcast_hitl_notification(
        cls,
        user_id: str,
        thread_id: str,
        tool_id: int,
        tool_title: str,
        details: str,
        input_data: Dict[str, Any],
        user_email: Optional[str] = None
    ) -> None:
        """
        1. Broadcasts WebSocket event to /ws/notifications/<user_id>/
        2. Sends styled HTML approval email to user
        """
        frontend_base = getattr(settings, 'FRONTEND_URL', 'http://localhost:3000').rstrip('/')
        approval_url = f"{frontend_base}/tools/hitl-review?thread_id={thread_id}&tool_id={tool_id}"

        clean_details = cls.sanitize_error_detail(details, max_len=180) if "error" in str(details).lower() else details

        # 1. Channels WebSocket Broadcast
        payload = {
            "type": "HITL_REQUEST",
            "thread_id": thread_id,
            "tool_id": tool_id,
            "tool_title": tool_title,
            "details": clean_details,
            "input_data": input_data,
            "approval_url": approval_url,
        }
        cls._send_user_ws(user_id=user_id, message_type="hitl.notification", payload=payload)

        # 2. HTML Email Notification
        try:
            company_name = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
            support_email = getattr(settings, 'COMPANY_SUPPORT_EMAIL', 'support@bodhixtech.local')
            target_email = user_email
            if not target_email and user_id:
                try:
                    from tools.models import UserOAuthToken, UserToolDeployment
                    tok = UserOAuthToken.objects.filter(user_id=user_id).exclude(account_email="").first()
                    if tok and tok.account_email:
                        target_email = tok.account_email
                    else:
                        dep = UserToolDeployment.objects.filter(user_id=user_id).exclude(google_email="").order_by("-created_at").first()
                        if dep and dep.google_email:
                            target_email = dep.google_email
                except Exception:
                    pass

            if not target_email:
                target_email = getattr(settings, 'DEFAULT_FROM_EMAIL', None) or getattr(settings, 'EMAIL_HOST_USER', None) or support_email

            context = {
                "company_name": company_name,
                "support_email": support_email,
                "tool_title": tool_title,
                "thread_id": thread_id,
                "details": details,
                "approval_url": approval_url,
            }

            html_message = render_to_string('emails/hitl_notification.html', context)
            plain_message = (
                f"Action Approval Required: {tool_title}\n"
                f"Thread ID: {thread_id}\n"
                f"Details: {details}\n"
                f"Review & Approve: {approval_url}\n"
            )

            EmailService.send_email(
                subject=f"[{company_name}] Action Authorization Required: {tool_title}",
                message=plain_message,
                recipient_list=[target_email],
                html_message=html_message,
                context="support",
                fail_silently=True,
            )
            app_logger.blueInfo("HITL email dispatched")
            app_logger.redInfo("HITL email dispatched to %s for thread %s", target_email, thread_id)
            notification_log.info("HITL notification dispatched", user_id=user_id, tool_id=tool_id, tool_title=tool_title, thread_id=thread_id)
        except Exception as exc:
            app_logger.blueError("Failed to dispatch HITL email: %s", str(exc))
            app_logger.redError("HITL email dispatch trace", exc=exc)
            notification_log.exception(exc, "Failed to dispatch HITL email", user_id=user_id, tool_id=tool_id, tool_title=tool_title, thread_id=thread_id)

    @classmethod
    def send_webhook_auth_failure_email(
        cls,
        tool_title: str,
        job_id: int,
        provider: str,
        error_message: str,
        user_email: Optional[str] = None,
        reauth_url: Optional[str] = None,
    ) -> None:
        """
        Sends email alert when an inbound webhook fails due to invalid/expired OAuth tokens.
        """
        try:
            company_name = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
            support_email = getattr(settings, 'COMPANY_SUPPORT_EMAIL', 'support@bodhixtech.local')
            target_email = user_email or getattr(settings, 'EMAIL_HOST_USER', None) or support_email

            if not reauth_url:
                frontend_base = getattr(settings, 'FRONTEND_URL', 'http://localhost:3000').rstrip('/')
                reauth_url = f"{frontend_base}/tools/oauth-reauth?job_id={job_id}"

            context = {
                "company_name": company_name,
                "support_email": support_email,
                "tool_title": tool_title,
                "job_id": job_id,
                "provider": provider,
                "error_message": error_message,
                "reauth_url": reauth_url,
            }

            html_message = render_to_string('emails/webhook_auth_failure.html', context)
            plain_message = (
                f"Webhook OAuth Error for {tool_title}\n"
                f"Job ID: {job_id}\n"
                f"Provider: {provider}\n"
                f"Error: {error_message}\n"
                f"Re-authenticate at: {reauth_url}\n"
            )

            EmailService.send_email(
                subject=f"[{company_name}] OAuth Re-authentication Needed for {tool_title}",
                message=plain_message,
                recipient_list=[target_email],
                html_message=html_message,
                context="support",
                fail_silently=True,
            )
            app_logger.blueInfo("Webhook OAuth failure alert sent for job %s", job_id)
            app_logger.redInfo("Webhook OAuth failure alert sent to %s for job %s", target_email, job_id)
            notification_log.info("Webhook OAuth failure alert email sent", job_id=job_id, tool_title=tool_title, provider=provider)
        except Exception as exc:
            app_logger.blueError("Failed to send webhook failure alert email: %s", str(exc))
            app_logger.redError("Webhook failure alert email trace", exc=exc)
            notification_log.exception(exc, "Failed to send webhook failure alert email", job_id=job_id, tool_title=tool_title, provider=provider)

    @classmethod
    def broadcast_tool_execution_failure_alert(
        cls,
        user_id: str,
        tool_title: str,
        failed_items: list,
        user_email: Optional[str] = None,
    ) -> None:
        """
        Broadcasts in-app WebSocket notification and sends an alert email to user's personal email
        when one or more tool plan items fail validation or execution.
        """
        if not failed_items:
            return

        company_name = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
        support_email = getattr(settings, 'COMPANY_SUPPORT_EMAIL', 'support@bodhixtech.local')
        target_email = user_email or getattr(settings, 'EMAIL_HOST_USER', None) or support_email

        # 1. Real-time WebSocket notification
        try:
            channel_layer = get_channel_layer()
            if channel_layer:
                payload = {
                    "type": "TOOL_EXECUTION_PARTIAL_FAILURE",
                    "tool_title": tool_title,
                    "failure_count": len(failed_items),
                    "failed_items": failed_items,
                }
                async_to_sync(channel_layer.group_send)(
                    f"user_{user_id}",
                    {
                        "type": "tool.failure.notification",
                        "payload": payload,
                    }
                )
                app_logger.blueInfo("Failure alert WebSocket delivered for '%s'", tool_title)
                app_logger.redInfo("Failure alert WebSocket delivered to user_%s for '%s'", user_id, tool_title)
        except Exception as ws_err:
            app_logger.blueError("Failed to dispatch execution failure WebSocket: %s", str(ws_err))
            app_logger.redError("Execution failure WebSocket trace", exc=ws_err)
            notification_log.exception(ws_err, "Failed to dispatch execution failure WebSocket", user_id=user_id, tool_title=tool_title)

        # 2. Email alert to user's personal email
        try:
            failure_lines = []
            for idx, item in enumerate(failed_items, 1):
                tool = item.get("tool", "unknown_tool")
                ref = item.get("item_reference", f"Item #{idx}")
                err = item.get("error_message", "Unknown error")
                err_type = item.get("error_type", "error")
                failure_lines.append(f"{idx}. [{tool.upper()}] Item: {ref} | Type: {err_type} | Issue: {err}")

            failures_text = "\n".join(failure_lines)

            plain_message = (
                f"Tool Execution Warning for '{tool_title}'\n\n"
                f"The following {len(failed_items)} item(s) could not be processed during tool execution:\n\n"
                f"{failures_text}\n\n"
                f"All valid items were successfully processed. Please review the item data or configurations above.\n\n"
                f"— {company_name}"
            )

            EmailService.send_email(
                subject=f"[{company_name}] Execution Warning: {len(failed_items)} item(s) failed in {tool_title}",
                message=plain_message,
                recipient_list=[target_email],
                context="support",
                fail_silently=True,
            )
            app_logger.blueInfo("Tool failure alert email dispatched for tool '%s'", tool_title)
            app_logger.redInfo("Tool failure alert email dispatched to %s for tool '%s'", target_email, tool_title)
        except Exception as mail_err:
            app_logger.blueError("Failed to dispatch tool failure alert email: %s", str(mail_err))
            app_logger.redError("Tool failure alert email trace", exc=mail_err)
            notification_log.exception(mail_err, "Failed to dispatch tool failure alert email", user_id=user_id, tool_title=tool_title)

    @classmethod
    def broadcast_webhook_completion(
        cls,
        user_id: str,
        tool_title: str,
        status: str,
        summary: str,
        result: Optional[Dict[str, Any]] = None,
        error_message: Optional[str] = None,
        user_email: Optional[str] = None,
        send_completion_email: bool = False,
    ) -> None:
        """
        Dispatches real-time WebSocket notification and optional email when an asynchronous
        webhook background execution finishes (completed or failed).
        """
        company_name = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
        support_email = getattr(settings, 'COMPANY_SUPPORT_EMAIL', 'support@bodhixtech.local')
        target_email = user_email or getattr(settings, 'EMAIL_HOST_USER', None) or support_email

        clean_err = cls.sanitize_error_detail(error_message, max_len=150)
        clean_sum = cls.sanitize_error_detail(summary, max_len=160) if status == "failed" else summary

        # 1. Real-time WebSocket event
        payload = {
            "type": "WEBHOOK_EXECUTION_COMPLETED" if status == "completed" else "WEBHOOK_EXECUTION_FAILED",
            "status": status,
            "tool_title": tool_title,
            "summary": clean_sum,
            "details": clean_sum,
            "result": result or {},
            "error": clean_err,
        }
        cls._send_user_ws(user_id=user_id, message_type="webhook.notification", payload=payload)

        # 2. Email notification on completion (when enabled on deployment/run) or failure
        if status == "completed" and send_completion_email and target_email:
            try:
                plain_message = (
                    f"Task Completed for '{tool_title}'\n\n"
                    f"Status: Completed\n"
                    f"Summary: {clean_sum}\n\n"
                    f"— {company_name}"
                )
                EmailService.send_email(
                    subject=f"[{company_name}] Task Completed: {tool_title}",
                    message=plain_message,
                    recipient_list=[target_email],
                    context="info",
                    fail_silently=True,
                )
                app_logger.blueInfo("Completion email sent for tool '%s'", tool_title)
                app_logger.redInfo("Completion email sent to %s for tool '%s'", target_email, tool_title)
            except Exception as mail_err:
                app_logger.blueError("Failed to dispatch completion email: %s", str(mail_err))
                app_logger.redError("Completion email dispatch trace", exc=mail_err)
                notification_log.exception(mail_err, "Failed to dispatch completion email", user_id=user_id, tool_title=tool_title)
        elif status == "failed" and error_message and target_email:
            try:
                plain_message = (
                    f"Webhook Processing Alert for '{tool_title}'\n\n"
                    f"Status: Failed\n"
                    f"Details: {clean_err or clean_sum}\n\n"
                    f"— {company_name}"
                )
                EmailService.send_email(
                    subject=f"[{company_name}] Webhook Execution Alert: {tool_title}",
                    message=plain_message,
                    recipient_list=[target_email],
                    context="info",
                    fail_silently=True,
                )
                app_logger.blueInfo("Webhook failure email alert sent for tool '%s'", tool_title)
                app_logger.redInfo("Webhook failure email alert sent to %s for tool '%s'", target_email, tool_title)
            except Exception as mail_err:
                app_logger.blueError("Failed to dispatch webhook failure email alert: %s", str(mail_err))
                app_logger.redError("Webhook failure email alert trace", exc=mail_err)
                notification_log.exception(mail_err, "Failed to dispatch webhook failure email alert", user_id=user_id, tool_title=tool_title)

    @classmethod
    def send_welcome_email(
        cls,
        user_email: str,
        user_name: Optional[str] = None,
        custom_message: Optional[str] = None,
    ) -> None:
        """
        Dispatches onboarding/welcome email using the dedicated BRAVO_HELLO_EMAIL address.
        """
        company_name = getattr(settings, 'COMPANY_NAME', 'BodhixTech')
        greeting_name = user_name or "Valued Member"
        body = custom_message or (
            f"Hello {greeting_name},\n\n"
            f"Welcome to {company_name}! Your agent automation workspace is now active and ready.\n"
            f"You can create, deploy, and monitor AI-driven workflows across email, webhooks, and Google integrations.\n\n"
            f"If you have any questions, feel free to reply to this email.\n\n"
            f"Warm regards,\n"
            f"The {company_name} Team"
        )
        try:
            EmailService.send_email(
                subject=f"Welcome to {company_name}!",
                message=body,
                recipient_list=[user_email],
                context="welcome",
                fail_silently=True,
            )
            app_logger.blueInfo("Welcome email sent via hello email sender")
            app_logger.redInfo("Welcome email sent to %s via hello email sender", user_email)
        except Exception as exc:
            app_logger.blueError("Failed to send welcome email: %s", exc)
            app_logger.redError("Welcome email failed for %s", user_email, exc=exc)
            notification_log.exception(exc, "Failed to send welcome email")

    @classmethod
    def broadcast_step_progress(
        cls,
        user_id: str,
        tool_title: str,
        step_name: str,
        details: str,
        status: str = "completed",
        step_index: int = 1,
        total_steps: int = 4,
    ) -> None:
        """
        Broadcasts on-app WebSocket notification only (STRICTLY NO EMAIL) for execution step progression.
        """
        if not user_id:
            return

        clean_step_details = cls.sanitize_error_detail(details, max_len=160) if status in ["failed", "error"] else details

        payload = {
            "type": "STEP_PROGRESS",
            "tool_title": tool_title,
            "step_name": step_name,
            "details": clean_step_details,
            "status": status,
            "step_index": step_index,
            "total_steps": total_steps,
            "timestamp": timezone.now().isoformat(),
        }
        cls._send_user_ws(user_id=user_id, message_type="step.notification", payload=payload)
        app_logger.blueInfo("Step progress WebSocket broadcast: [%s] (%s)", step_name, status)
        app_logger.redInfo("Step progress WebSocket broadcast to user_%s: [%s] %s", user_id, step_name, details)

