import json
import logging
import sys
import traceback
from typing import Any, Dict, Optional

from django.conf import settings


BLUE = "\033[94m"
RED = "\033[91m"
RESET = "\033[0m"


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

    def format(self, record: logging.LogRecord) -> str:
        asctime = self.formatTime(record, datefmt="%Y-%m-%d %H:%M:%S")
        color_tag = getattr(record, "log_color", "BLUE")
        kind = getattr(record, "log_kind", "INFO")
        ansi = RED if color_tag == "RED" else BLUE

        msg = record.getMessage()

        if color_tag == "RED" and kind == "ERROR":
            location = f"{record.filename}:{record.lineno} in {record.funcName}"
            header = f"{ansi}[{asctime}] [RED][ERROR] [{location}]{RESET}"
            output = f"{header}: {msg}"
            if record.exc_info and not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
            if record.exc_text:
                output = f"{output}\n{record.exc_text}"
            return output

        if color_tag == "RED":
            location = f"{record.filename}:{record.lineno}"
            return f"{ansi}[{asctime}] [RED][{kind}] [{location}]{RESET}: {msg}"

        if kind == "ERROR":
            return f"{ansi}[{asctime}] [BLUE][ERROR]{RESET}: {msg}"

        return f"{ansi}[{asctime}] [BLUE][INFO]{RESET}: {msg}"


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

        tb_str = None
        if exc:
            tb_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))

        self.blueError("[%s] Critical error on '%s': %s", category.upper(), resolved_tool_name or "Unknown", message, stacklevel=4)
        self.redError(
            "[%s] Critical error details on '%s' (%s) | deployer=%s | context=%s",
            category.upper(),
            resolved_tool_name or "Unknown",
            resolved_tool_slug,
            (deployer_data or {}).get("user_id", ""),
            execution_context or {},
            exc=exc,
            stacklevel=4,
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
