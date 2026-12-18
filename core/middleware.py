import json
from typing import Any, Optional, Tuple
from core.logger import set_sentry_trace_context


def _extract_ids_from_request(request) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Extracts user_id, tool_id, and deployment_id from headers, query params,
    authenticated request attributes, or JSON request body for Sentry trace tags.
    """
    user_id = (
        getattr(request, "user_id", None)
        or getattr(getattr(request, "user", None), "user_id", None)
        or request.headers.get("X-User-Id")
        or request.GET.get("user_id")
        or request.GET.get("userId")
    )
    tool_id = request.GET.get("tool_id") or request.GET.get("toolId")
    deployment_id = request.GET.get("deployment_id") or request.GET.get("deploymentId")

    resolver = getattr(request, "resolver_match", None)
    if resolver and getattr(resolver, "kwargs", None):
        kw = resolver.kwargs
        if not tool_id and "pk" in kw and "/tools/" in (request.path or ""):
            tool_id = kw.get("pk")
        if not tool_id and "tool_id" in kw:
            tool_id = kw.get("tool_id")
        if not deployment_id and "deployment_id" in kw:
            deployment_id = kw.get("deployment_id")

    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        try:
            body = request.body
            if body and len(body) <= 262144:
                payload = json.loads(body.decode("utf-8"))
                if isinstance(payload, dict):
                    user_id = user_id or payload.get("user_id") or payload.get("userId") or payload.get("author_id")
                    tool_id = tool_id or payload.get("tool_id") or payload.get("toolId")
                    deployment_id = deployment_id or payload.get("deployment_id") or payload.get("deploymentId")
        except Exception:
            pass

    return user_id, tool_id, deployment_id


class SentryTraceContextMiddleware:
    """
    Attaches user_id, tool_id, and deployment_id to Sentry traces, transactions,
    and user scopes on both request entry and after DRF view execution.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user_id, tool_id, deployment_id = _extract_ids_from_request(request)
        set_sentry_trace_context(
            user_id=user_id,
            tool_id=tool_id,
            deployment_id=deployment_id,
        )

        try:
            return self.get_response(request)
        finally:
            post_uid, post_tid, post_did = _extract_ids_from_request(request)
            view_ctx: dict[str, Any] = getattr(request, "_sentry_trace_ctx", {}) or {}
            set_sentry_trace_context(
                user_id=view_ctx.get("user_id") or post_uid or user_id,
                tool_id=view_ctx.get("tool_id") or post_tid or tool_id,
                deployment_id=view_ctx.get("deployment_id") or post_did or deployment_id,
            )
