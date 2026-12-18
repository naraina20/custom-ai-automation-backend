from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from django.db import connection, connections
import sentry_sdk

from core.logger import app_logger, webhook_queue_log, set_sentry_trace_context
from tools.models import WebhookEventJob
from tools.services.graph_engine import GraphEngine
from tools.services.notification_service import NotificationService


class WebhookQueue:
    """
    Database-backed asynchronous queue for executing AI Agent workflows from webhooks.
    Uses Supabase PostgreSQL for job persistence, state tracking, and ThreadPoolExecutor
    for fast non-blocking background task execution without Redis.
    """
    _executor: Optional[ThreadPoolExecutor] = None

    @staticmethod
    def _should_send_completion_email(job: WebhookEventJob) -> bool:
        deploy_data = job.deploy_tool_data if isinstance(job.deploy_tool_data, dict) else {}
        if "notify_on_completion" in deploy_data:
            return bool(deploy_data.get("notify_on_completion"))
        return bool(getattr(job.deployment, "notify_on_completion", False))

    @staticmethod
    def _resolve_job_user_email(job: WebhookEventJob) -> str:
        deployer = job.deployer_data if isinstance(job.deployer_data, dict) else {}
        deploy_data = job.deploy_tool_data if isinstance(job.deploy_tool_data, dict) else {}
        return (
            deployer.get("email")
            or deploy_data.get("google_email")
            or (job.deployment.google_email if job.deployment else "")
            or ""
        )

    @classmethod
    def get_executor(cls) -> ThreadPoolExecutor:
        if cls._executor is None:
            cls._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="webhook_worker")
        return cls._executor

    @classmethod
    def enqueue_job(cls, job_id: int) -> None:
        """
        Dispatches background execution for a WebhookEventJob.
        """
        executor = cls.get_executor()
        executor.submit(cls._run_job_safe, job_id)

    @classmethod
    def _run_job_safe(cls, job_id: int) -> None:
        with sentry_sdk.start_span(
            name="webhook.execute_job",
            attributes={"sentry.op": "task.webhook", "job_id": job_id},
        ):
            cls._run_job_impl(job_id)

    @classmethod
    def _run_job_impl(cls, job_id: int) -> None:
        # Ensure a clean thread-local DB connection for this background worker
        try:
            connection.close()
            connections.close_all()
        except Exception:
            pass

        try:
            job = WebhookEventJob.objects.select_related('tool', 'deployment').filter(id=job_id).first()
            if not job:
                app_logger.blueError("WebhookQueue: Job #%s not found in database.", job_id)
                return

            set_sentry_trace_context(
                user_id=job.user_id,
                tool_id=job.tool_id,
                deployment_id=job.deployment_id,
            )

            job.status = 'processing'
            job.save(update_fields=['status', 'updated_at'])

            app_logger.blueInfo("WebhookQueue: Worker started processing Job #%s for '%s'", job.id, job.tool.title)
            app_logger.redInfo("WebhookQueue Job #%s idempotency_key=%s", job.id, job.idempotency_key)
            webhook_queue_log.info(
                f"Worker started processing Job #{job.id} for '{job.tool.title}'",
                job_id=job.id,
                user_id=job.user_id,
                tool_id=job.tool_id,
                deployment_id=job.deployment_id,
            )

            # Build comprehensive execution payload
            raw_payload = job.webhook_data
            payload = {
                "webhook_payload": raw_payload,
                "webhook_data": job.webhook_data,
                "deploy_tool_data": job.deploy_tool_data,
                "deployer_data": job.deployer_data,
                "tool_owner_data": job.tool_owner_data,
                "user_details": job.deployer_data,
                "user_tool_data": job.deploy_tool_data,
                "user_config": job.deploy_tool_data,
            }
            if isinstance(raw_payload, dict):
                for k, v in raw_payload.items():
                    if k not in payload:
                        payload[k] = v
            if isinstance(job.deploy_tool_data, dict):
                for k, v in job.deploy_tool_data.items():
                    if k not in payload:
                        payload[k] = v

            # Explicitly propagate documents if present in raw_payload or deploy_tool_data
            job_docs = (
                (raw_payload.get("documents") if isinstance(raw_payload, dict) else None)
                or (job.deploy_tool_data.get("documents") if isinstance(job.deploy_tool_data, dict) else None)
            )
            if job_docs:
                payload["documents"] = job_docs

            execution_response = GraphEngine.run_flow(
                tool_id=job.tool.id,
                input_data=payload,
                user_id=job.user_id,
                deployment_id=job.deployment_id,
                deploy_tool_data=job.deploy_tool_data,
                webhook_data=job.webhook_data,
                deployer_data=job.deployer_data,
                tool_owner_data=job.tool_owner_data,
            )

            resp_status = execution_response.get('status')
            thread_id = execution_response.get('thread_id', '')

            if resp_status == 'pending_human_approval':
                job.status = 'pending_hitl'
                job.thread_id = thread_id
                job.result = execution_response if isinstance(execution_response, dict) else {}
                job.save(update_fields=['status', 'thread_id', 'result', 'updated_at'])
                app_logger.blueInfo("WebhookQueue: Job #%s paused awaiting HITL approval.", job.id)

            elif resp_status == 'completed':
                job.status = 'completed'
                job.thread_id = thread_id
                job.result = execution_response.get('result') or {}
                job.save(update_fields=['status', 'thread_id', 'result', 'updated_at'])
                app_logger.blueInfo("WebhookQueue: Job #%s for '%s' COMPLETED successfully.", job.id, job.tool.title)
                webhook_queue_log.info(
                    f"Job #{job.id} COMPLETED for '{job.tool.title}'",
                    job_id=job.id,
                    user_id=job.user_id,
                    tool_id=job.tool_id,
                    deployment_id=job.deployment_id,
                    thread_id=thread_id,
                )

                # Broadcast notification to user
                NotificationService.broadcast_webhook_completion(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    status='completed',
                    summary=(job.result or {}).get('summary', f"Workflow execution completed for '{job.tool.title}'."),
                    result=job.result,
                    user_email=cls._resolve_job_user_email(job),
                    send_completion_email=cls._should_send_completion_email(job),
                )

            else:
                err_msg = str(execution_response.get('error', 'Execution returned an error status'))
                job.status = 'failed'
                job.thread_id = thread_id
                job.error_message = err_msg
                job.save(update_fields=['status', 'thread_id', 'error_message', 'updated_at'])
                app_logger.blueError("WebhookQueue: Job #%s for '%s' failed: %s", job.id, job.tool.title, err_msg)
                webhook_queue_log.error(
                    f"Job #{job.id} failed for '{job.tool.title}': {err_msg}",
                    job_id=job.id,
                    user_id=job.user_id,
                    tool_id=job.tool_id,
                    deployment_id=job.deployment_id,
                    thread_id=thread_id,
                )

                NotificationService.broadcast_webhook_completion(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    status='failed',
                    summary=f"Execution error on '{job.tool.title}': {err_msg}",
                    error_message=err_msg,
                    user_email=job.deployer_data.get('email')
                )

        except Exception as exc:
            app_logger.blueError("WebhookQueue: Fatal worker exception on Job #%s: %s", job_id, exc)
            app_logger.redError("WebhookQueue: Fatal worker exception on Job #%s", job_id, exc=exc)
            webhook_queue_log.exception(exc, f"Fatal worker exception on Job #{job_id}", job_id=job_id)
            try:
                job = WebhookEventJob.objects.filter(id=job_id).first()
                if job:
                    job.status = 'failed'
                    job.error_message = str(exc)
                    job.save(update_fields=['status', 'error_message', 'updated_at'])
                    app_logger.log_critical(
                        message=f"Fatal worker exception on Job #{job_id}: {exc}",
                        category="webhook_error",
                        exc=exc,
                        tool=job.tool,
                        tool_name=job.tool.title,
                        tool_slug=job.tool.slug,
                        deploy_tool_data=job.deploy_tool_data,
                        webhook_data=job.webhook_data,
                        deployer_data=job.deployer_data,
                        tool_owner_data=job.tool_owner_data,
                        execution_context={"job_id": job_id, "queue": "WebhookQueue"}
                    )
                    NotificationService.broadcast_webhook_completion(
                        user_id=job.user_id,
                        tool_title=job.tool.title,
                        status='failed',
                        summary=f"Worker crashed during execution: {str(exc)}",
                        error_message=str(exc),
                        user_email=job.deployer_data.get('email')
                    )
            except Exception:
                pass
        finally:
            try:
                connection.close()
                connections.close_all()
            except Exception:
                pass

    @classmethod
    def enqueue_resume_hitl(cls, job_id: int, thread_id: str, decision: str, feedback: str = "") -> None:
        """
        Dispatches background execution for resuming a paused HITL WebhookEventJob.
        """
        executor = cls.get_executor()
        executor.submit(cls._run_resume_safe, job_id, thread_id, decision, feedback)

    @classmethod
    def _run_resume_safe(cls, job_id: int, thread_id: str, decision: str, feedback: str = "") -> None:
        with sentry_sdk.start_span(
            name="webhook.resume_job",
            attributes={"sentry.op": "task.webhook", "job_id": job_id, "thread_id": thread_id},
        ):
            cls._run_resume_impl(job_id, thread_id, decision, feedback)

    @classmethod
    def _run_resume_impl(cls, job_id: int, thread_id: str, decision: str, feedback: str = "") -> None:
        # Ensure a clean thread-local DB connection for this background worker
        try:
            connection.close()
            connections.close_all()
        except Exception:
            pass

        try:
            job = WebhookEventJob.objects.select_related('tool', 'deployment').filter(id=job_id).first()
            if not job:
                app_logger.blueError("WebhookQueue: Job #%s not found in database for HITL resumption.", job_id)
                return

            set_sentry_trace_context(
                user_id=job.user_id,
                tool_id=job.tool_id,
                deployment_id=job.deployment_id,
            )

            hitl_resp_val = feedback.strip() if (feedback and feedback.strip()) else ("approved" if decision.lower().strip() in ["approve", "approved"] else "rejected")
            job.status = 'processing'
            job.hitl_response = hitl_resp_val
            wh_data = job.webhook_data if isinstance(job.webhook_data, dict) else {}
            wh_data["hitl_response"] = hitl_resp_val
            job.webhook_data = wh_data
            job.save(update_fields=['status', 'hitl_response', 'webhook_data', 'updated_at'])

            app_logger.blueInfo("WebhookQueue: Resuming Job #%s for '%s' with decision '%s'", job.id, job.tool.title, decision)
            webhook_queue_log.info(
                f"Resuming Job #{job.id} with decision '{decision}'",
                job_id=job.id,
                user_id=job.user_id,
                tool_id=job.tool_id,
                deployment_id=job.deployment_id,
                thread_id=thread_id,
            )

            # Send immediate on-app socket update that execution is resuming
            NotificationService.broadcast_step_progress(
                user_id=job.user_id,
                tool_title=job.tool.title,
                step_name="HITL Gatekeeper",
                details=f"Decision '{decision}' received. Resuming workflow execution...",
                status="processing",
                step_index=3,
                total_steps=4
            )

            # Resume the LangGraph execution flow
            execution_response = GraphEngine.resume_flow(
                thread_id=thread_id,
                decision=decision,
                feedback=feedback
            )

            resp_status = execution_response.get('status')

            if resp_status == 'completed':
                job.status = 'completed'
                job.thread_id = thread_id
                job.hitl_response = hitl_resp_val
                wh_data = job.webhook_data if isinstance(job.webhook_data, dict) else {}
                wh_data["hitl_response"] = hitl_resp_val
                job.webhook_data = wh_data
                job.result = execution_response.get('result') or {}
                job.save(update_fields=['status', 'thread_id', 'hitl_response', 'webhook_data', 'result', 'updated_at'])
                app_logger.blueInfo("WebhookQueue: Job #%s for '%s' COMPLETED after HITL resume.", job.id, job.tool.title)

                # Send on-app socket update for tool executor
                NotificationService.broadcast_step_progress(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    step_name="Tool Executor",
                    details="All workflow actions completed successfully.",
                    status="completed",
                    step_index=4,
                    total_steps=4
                )

                # Broadcast completion notification
                NotificationService.broadcast_webhook_completion(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    status='completed',
                    summary=(job.result or {}).get('summary', f"Workflow execution completed for '{job.tool.title}'."),
                    result=job.result,
                    user_email=cls._resolve_job_user_email(job),
                    send_completion_email=cls._should_send_completion_email(job),
                )

            elif resp_status == 'rejected':
                msg = execution_response.get('message', 'Execution was declined by user.')
                job.status = 'failed'
                job.thread_id = thread_id
                job.hitl_response = hitl_resp_val
                wh_data = job.webhook_data if isinstance(job.webhook_data, dict) else {}
                wh_data["hitl_response"] = hitl_resp_val
                job.webhook_data = wh_data
                job.error_message = msg
                job.save(update_fields=['status', 'thread_id', 'hitl_response', 'webhook_data', 'error_message', 'updated_at'])
                app_logger.blueInfo("WebhookQueue: Job #%s for '%s' was rejected during HITL.", job.id, job.tool.title)

                NotificationService.broadcast_step_progress(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    step_name="HITL Gatekeeper",
                    details=f"Workflow was rejected: {msg}",
                    status="failed",
                    step_index=3,
                    total_steps=4
                )

                NotificationService.broadcast_webhook_completion(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    status='failed',
                    summary=f"Execution rejected: {msg}",
                    error_message=msg,
                    user_email=job.deployer_data.get('email')
                )

            else:
                err_msg = str(execution_response.get('error', execution_response.get('message', 'Resumed execution failed.')))
                job.status = 'failed'
                job.thread_id = thread_id
                job.error_message = err_msg
                job.save(update_fields=['status', 'thread_id', 'error_message', 'updated_at'])
                app_logger.blueError("WebhookQueue: Job #%s for '%s' failed after HITL resume: %s", job.id, job.tool.title, err_msg)

                NotificationService.broadcast_step_progress(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    step_name="Tool Executor",
                    details=f"Execution error: {err_msg}",
                    status="failed",
                    step_index=4,
                    total_steps=4
                )

                NotificationService.broadcast_webhook_completion(
                    user_id=job.user_id,
                    tool_title=job.tool.title,
                    status='failed',
                    summary=f"Execution error on '{job.tool.title}': {err_msg}",
                    error_message=err_msg,
                    user_email=job.deployer_data.get('email')
                )

        except Exception as exc:
            app_logger.blueError("WebhookQueue: Fatal worker exception on Job #%s during resume: %s", job_id, exc)
            app_logger.redError("WebhookQueue: Fatal worker exception on Job #%s during resume", job_id, exc=exc)
            webhook_queue_log.exception(exc, f"Fatal worker exception on Job #{job_id} during resume", job_id=job_id, thread_id=thread_id)
            try:
                job = WebhookEventJob.objects.filter(id=job_id).first()
                if job:
                    job.status = 'failed'
                    job.error_message = str(exc)
                    job.save(update_fields=['status', 'error_message', 'updated_at'])
                    NotificationService.broadcast_webhook_completion(
                        user_id=job.user_id,
                        tool_title=job.tool.title,
                        status='failed',
                        summary=f"Worker crashed during resumed execution: {str(exc)}",
                        error_message=str(exc),
                        user_email=job.deployer_data.get('email')
                    )
            except Exception:
                pass
        finally:
            try:
                connection.close()
                connections.close_all()
            except Exception:
                pass

