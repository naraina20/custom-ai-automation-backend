import json
import logging
import sys
import threading
import traceback
from typing import Any, Dict, Optional

import sentry_sdk
from django.conf import settings


BLUE = "\033[94m"
RED = "\033[91m"
RESET = "\033[0m"

# 5 alternating non-red ANSI colors for sequential INFO log message text
LOG_TEXT_PALETTE = (
    "\033[96m",  # Cyan
    "\033[92m",  # Green
    "\033[93m",  # Yellow
    "\033[95m",  # Magenta
    "\033[97m",  # Bright White
)


def _is_debug_enabled() -> bool:
    try:
        return bool(getattr(settings, "DEBUG", False))
    except Exception:
        return False


def _format_details(details: Any) -> str:
    if details is None:
        return ""
    if isinstance(details, str):
        return f" | {details}" if details else ""
    try:
        return f"\n{json.dumps(details, default=str, indent=2)}"
    except Exception:
        return f" | Details: {details}"


class CustomAppFormatter(logging.Formatter):
    """
    Single unified formatter for CustomAppLogger:
    - blueInfo:  always logged, general non-sensitive info.
    - redInfo:   logged only when DEBUG=True, sensitive/query/payload diagnostics.
    - blueError: always logged, concise error message WITHOUT stack trace.
    - redError:  logged only when DEBUG=True, detailed error WITH stack trace.
    """

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._palette_lock = threading.Lock()
        self._palette_idx = 0

    def _next_info_color(self) -> str:
        with self._palette_lock:
            color = LOG_TEXT_PALETTE[self._palette_idx % len(LOG_TEXT_PALETTE)]
            self._palette_idx += 1
            return color

    def format(self, record: logging.LogRecord) -> str:
        asctime = self.formatTime(record, datefmt="%Y-%m-%d %H:%M:%S")
        color_tag = getattr(record, "log_color", "BLUE")
        kind = getattr(record, "log_kind", "INFO")

        msg = record.getMessage()

        if kind == "ERROR":
            if color_tag == "RED":
                location = f"{record.filename}:{record.lineno} in {record.funcName}"
                output = f"{RED}[{asctime}] [ERROR] [{location}]: {msg}"
            else:
                output = f"{RED}[{asctime}] [ERROR]: {msg}"

            if color_tag == "RED":
                if record.exc_info and not record.exc_text:
                    record.exc_text = self.formatException(record.exc_info)
                if record.exc_text:
                    output = f"{output}\n{record.exc_text}"
            return f"{output}{RESET}"

        msg_color = self._next_info_color()
        if color_tag == "RED":
            location = f"{record.filename}:{record.lineno}"
            return f"{BLUE}[{asctime}] [{kind}] [{location}]{RESET}: {msg_color}{msg}{RESET}"

        return f"{BLUE}[{asctime}] [{kind}]{RESET}: {msg_color}{msg}{RESET}"


class CustomAppLogger(logging.Logger):
    """
    Single custom application logger replacing all default Python/Django/AppLogger loggers.
    """

    def __init__(self, name: str = "custom_ai_tools"):
        super().__init__(name, level=logging.DEBUG)
        self.propagate = False
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(CustomAppFormatter())
        self.addHandler(handler)

    def _emit(
        self,
        level: int,
        log_color: str,
        log_kind: str,
        msg: Any,
        *args: Any,
        details: Any = None,
        exc: Optional[BaseException] = None,
        exc_info: Any = None,
        stacklevel: int = 3,
        **kwargs: Any,
    ) -> None:
        text = str(msg)
        if details is not None:
            text = f"{text}{_format_details(details)}"

        extra = dict(kwargs.pop("extra", {}) or {})
        extra["log_color"] = log_color
        extra["log_kind"] = log_kind

        resolved_exc_info: Any = False
        if log_color == "RED" and log_kind == "ERROR":
            if exc is not None:
                resolved_exc_info = (type(exc), exc, exc.__traceback__)
            elif exc_info is not None:
                resolved_exc_info = exc_info
            else:
                # Attach current active exception traceback if inside an except block
                cur_exc = sys.exc_info()
                resolved_exc_info = cur_exc if cur_exc[0] is not None else False

        kwargs["extra"] = extra
        kwargs["exc_info"] = resolved_exc_info
        kwargs.setdefault("stacklevel", stacklevel)
        super().log(level, text, *args, **kwargs)

    def blueInfo(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        """General non-sensitive info. Always logged regardless of DEBUG."""
        self._emit(logging.INFO, "BLUE", "INFO", msg, *args, **kwargs)

    def redInfo(self, msg: Any, *args: Any, details: Any = None, **kwargs: Any) -> None:
        """Sensitive / query / payload / diagnostic info. Logged ONLY when DEBUG=True."""
        if not _is_debug_enabled():
            return
        self._emit(logging.INFO, "RED", "INFO", msg, *args, details=details, **kwargs)

    def blueError(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        """Error message only (no stack trace). Always logged regardless of DEBUG."""
        kwargs.pop("exc", None)
        kwargs.pop("exc_info", None)
        self._emit(logging.ERROR, "BLUE", "ERROR", msg, *args, **kwargs)

    def redError(
        self,
        msg: Any,
        *args: Any,
        exc: Optional[BaseException] = None,
        exc_info: Any = True,
        **kwargs: Any,
    ) -> None:
        """Detailed error with stack trace / sensitive context. Logged ONLY when DEBUG=True."""
        if not _is_debug_enabled():
            return
        self._emit(logging.ERROR, "RED", "ERROR", msg, *args, exc=exc, exc_info=exc_info, **kwargs)

    def log_critical(
        self,
        message: str,
        category: str = "general",
        exc: Optional[Exception] = None,
        tool: Optional[Any] = None,
        tool_name: str = "",
        tool_slug: str = "",
        deploy_tool_data: Optional[Dict[str, Any]] = None,
        webhook_data: Optional[Any] = None,
        deployer_data: Optional[Dict[str, Any]] = None,
        tool_owner_data: Optional[Dict[str, Any]] = None,
        execution_context: Optional[Dict[str, Any]] = None,
    ) -> Optional[Any]:
        """
        Logs a critical error (blueError message always; redError with trace/details when DEBUG=True)
        and persists a CriticalErrorLog record in the database.
        """
        resolved_tool_name = tool_name or (tool.title if tool and hasattr(tool, "title") else "")
        resolved_tool_slug = tool_slug or (tool.slug if tool and hasattr(tool, "slug") else "")
        resolved_tool_id = getattr(tool, "pk", None) if tool and hasattr(tool, "pk") else (tool if isinstance(tool, int) else None)
        resolved_user_id = (deployer_data or {}).get("user_id") or ""
        resolved_deployment_id = (
            (deploy_tool_data or {}).get("deployment_id")
            or (execution_context or {}).get("deployment_id")
        )

        tb_str = None
        if exc:
            tb_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))

        self.blueError("[%s] Critical error on '%s': %s", category.upper(), resolved_tool_name or "Unknown", message, stacklevel=4)
        self.redError(
            "[%s] Critical error details on '%s' (%s) | deployer=%s | context=%s",
            category.upper(),
            resolved_tool_name or "Unknown",
            resolved_tool_slug,
            resolved_user_id,
            execution_context or {},
            exc=exc,
            stacklevel=4,
        )
        ServiceLogger("critical_error").exception(
            exc,
            f"[{category.upper()}] {message}",
            category=category,
            tool_name=resolved_tool_name,
            tool_slug=resolved_tool_slug,
            user_id=resolved_user_id,
            tool_id=resolved_tool_id,
            deployment_id=resolved_deployment_id,
            execution_context=execution_context or {},
        )

        try:
            from tools.models import CriticalErrorLog

            tool_instance = None
            if tool and hasattr(tool, "pk"):
                tool_instance = tool
            elif isinstance(tool, int):
                from tools.models import CustomTool
                tool_instance = CustomTool.objects.filter(pk=tool).first()

            return CriticalErrorLog.objects.create(
                tool=tool_instance,
                tool_name=resolved_tool_name,
                tool_slug=resolved_tool_slug,
                error_category=category,
                error_message=str(message),
                stack_trace=tb_str,
                deploy_tool_data=deploy_tool_data or {},
                webhook_data=webhook_data,
                deployer_data=deployer_data or {},
                tool_owner_data=tool_owner_data or {},
                execution_context=execution_context or {},
            )
        except Exception as db_err:
            self.blueError("Failed to persist CriticalErrorLog: %s", db_err, stacklevel=4)
            self.redError("CriticalErrorLog DB persistence trace", exc=db_err, stacklevel=4)
            return None


# Single unified custom logger instance used across the entire backend
app_logger = CustomAppLogger("custom_ai_tools")


_SENSITIVE_KEY_PARTS = ("password", "secret", "token", "api_key", "authorization", "credential")


def _is_sensitive_key(key: str) -> bool:
    lower = str(key).lower()
    return any(part in lower for part in _SENSITIVE_KEY_PARTS)


def _redact_sensitive(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if _is_sensitive_key(k) else _redact_sensitive(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive(v) for v in value]
    return value


def _sanitize_sentry_value(value: Any, key: Optional[str] = None) -> Any:
    if key and _is_sensitive_key(key):
        return "[REDACTED]"
    cleaned = _redact_sensitive(value)
    if isinstance(cleaned, (str, int, float, bool)):
        return cleaned
    if cleaned is None:
        return ""
    try:
        return json.dumps(cleaned, default=str)
    except Exception:
        return str(cleaned)


def _sentry_logs_and_errors_enabled() -> bool:
    try:
        from django.conf import settings
        if settings.configured:
            return bool(getattr(settings, "SENTRY_CAPTURE_LOGS_AND_ERRORS", True))
    except Exception:
        pass
    return True


def set_sentry_trace_context(
    user_id: Optional[Any] = None,
    tool_id: Optional[Any] = None,
    deployment_id: Optional[Any] = None,
    **extra_tags: Any,
) -> None:
    """
    Attaches user_id, tool_id, and deployment_id to Sentry's active trace,
    transaction, current span, and scope so traces and profiling views can
    be filtered by these fields.
    """
    try:
        uid = str(user_id).strip() if user_id not in (None, "", "anonymous", "AnonymousUser") else None
        tid = str(tool_id).strip() if tool_id not in (None, "") else None
        did = str(deployment_id).strip() if deployment_id not in (None, "") else None

        if uid:
            sentry_sdk.set_user({"id": uid})
            sentry_sdk.set_tag("user_id", uid)
        if tid:
            sentry_sdk.set_tag("tool_id", tid)
        if did:
            sentry_sdk.set_tag("deployment_id", did)
        for k, v in extra_tags.items():
            if v not in (None, ""):
                sentry_sdk.set_tag(k, str(_sanitize_sentry_value(v, key=k)))

        span = sentry_sdk.get_current_span()
        if span is not None:
            attrs = {}
            if uid:
                attrs["user_id"] = uid
            if tid:
                attrs["tool_id"] = tid
            if did:
                attrs["deployment_id"] = did
            for k, v in extra_tags.items():
                if v not in (None, ""):
                    attrs[k] = _sanitize_sentry_value(v, key=k)

            if attrs:
                span.set_attributes(attrs)
                segment = getattr(span, "_segment", None)
                if segment is not None and segment is not span:
                    segment.set_attributes(attrs)
    except Exception:
        pass


class ServiceLogger:
    """
    Structured Sentry logger with per-service / per-view / per-graph-node filtering
    and standardized filter attributes (service, node, user_id, tool_id, deployment_id).
    """

    _TAG_KEYS = ("service", "node", "user_id", "tool_id", "deployment_id")

    def __init__(self, service: str, **default_fields: Any):
        self.service = service
        self.default_fields = {k: v for k, v in default_fields.items() if v is not None}

    def _build_attributes(self, fields: Dict[str, Any]) -> Dict[str, Any]:
        merged = {**self.default_fields, **fields}
        # Normalize userId alias to user_id if provided
        if "userId" in merged and "user_id" not in merged:
            merged["user_id"] = merged.pop("userId")
        else:
            merged.pop("userId", None)

        attrs: Dict[str, Any] = {"service": self.service}
        for key, val in merged.items():
            if val is None or val == "":
                continue
            attrs[key] = _sanitize_sentry_value(val, key=key)
        return attrs

    def _log(self, level: str, message: str, fields: Dict[str, Any]) -> None:
        attrs = self._build_attributes(fields)
        set_sentry_trace_context(
            user_id=attrs.get("user_id"),
            tool_id=attrs.get("tool_id"),
            deployment_id=attrs.get("deployment_id"),
        )
        if not _sentry_logs_and_errors_enabled():
            return
        try:
            getattr(sentry_sdk.logger, level)(
                f"[{self.service}] {message}",
                attributes=attrs,
            )
        except Exception:
            pass

    def info(self, message: str, **fields: Any) -> None:
        self._log("info", message, fields)

    def warning(self, message: str, **fields: Any) -> None:
        self._log("warning", message, fields)

    def error(self, message: str, **fields: Any) -> None:
        self._log("error", message, fields)

    def exception(self, exc: Optional[BaseException], message: str, **fields: Any) -> None:
        attrs = self._build_attributes(fields)
        if exc is not None:
            attrs["error_type"] = type(exc).__name__

        set_sentry_trace_context(
            user_id=attrs.get("user_id"),
            tool_id=attrs.get("tool_id"),
            deployment_id=attrs.get("deployment_id"),
        )
        if not _sentry_logs_and_errors_enabled():
            return

        try:
            sentry_sdk.logger.error(f"[{self.service}] {message}", attributes=attrs)
            with sentry_sdk.new_scope() as scope:
                for tag_key in self._TAG_KEYS:
                    if tag_key in attrs and attrs[tag_key] != "":
                        scope.set_tag(tag_key, str(attrs[tag_key]))
                if "user_id" in attrs and attrs["user_id"]:
                    scope.set_user({"id": str(attrs["user_id"])})
                scope.set_context("details", attrs)
                if exc is not None:
                    sentry_sdk.capture_exception(exc)
                else:
                    sentry_sdk.capture_message(f"[{self.service}] {message}", level="error")
        except Exception:
            pass


# Service loggers
email_log = ServiceLogger("email_service")
auth_log = ServiceLogger("auth_service")
oauth_log = ServiceLogger("oauth_service")
llm_log = ServiceLogger("llm_router")
sheets_log = ServiceLogger("sheets_service")
google_exec_log = ServiceLogger("google_executor")
notification_log = ServiceLogger("notification_service")
webhook_queue_log = ServiceLogger("webhook_queue")
general_tools_log = ServiceLogger("general_tools")
file_upload_log = ServiceLogger("image_service")
task_extractor_log = ServiceLogger("task_extractor")
user_service_log = ServiceLogger("user_service")
websocket_log = ServiceLogger("websocket_consumer")

# View loggers
tools_view_log = ServiceLogger("tools_views")
agent_view_log = ServiceLogger("agent_views")
webhooks_view_log = ServiceLogger("webhooks_views")
oauth_view_log = ServiceLogger("oauth_views")
sheets_view_log = ServiceLogger("sheets_views")
tax_chat_view_log = ServiceLogger("tax_chat_views")

# GraphEngine & per-node loggers (filterable by service OR node, plus user_id/tool_id/deployment_id)
graph_log = ServiceLogger("graph_engine")
node_tool_selector_log = ServiceLogger("graph_node.tool_selector", node="tool_selector")
node_context_creator_log = ServiceLogger("graph_node.context_creator_node", node="context_creator_node")
node_tool_planner_log = ServiceLogger("graph_node.tool_planner", node="tool_planner")
node_hitl_gatekeeper_log = ServiceLogger("graph_node.hitl_gatekeeper", node="hitl_gatekeeper")
node_tool_executor_log = ServiceLogger("graph_node.tool_executor", node="tool_executor")
