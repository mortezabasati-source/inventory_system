"""Content-free assistant diagnostics, mirrored to stderr for container logging."""
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import RLock

from modules.analytics_tools import SPECS

DEFAULT_LOG_PATH = Path(__file__).resolve().parents[1] / "logs" / "assistant.jsonl"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3
_LOCK = RLock()
_handler = None
_handler_path = None
_failure_reported = False

_EVENTS = {
    "question_received", "snapshot_started", "snapshot_finished", "snapshot_failed",
    "request_started", "request_finished", "request_failed", "unexpected_error",
    "model_request_started", "model_request_finished", "model_request_failed",
    "model_retry_scheduled", "model_payload_prepared",
    "tool_started", "tool_finished", "tool_failed", "recovery_requested",
    "analysis_completed", "budget_exceeded",
}
_COUNTS = {
    "prompt_chars", "history_turns", "duration_ms", "round", "tool_calls",
    "evidence_count", "row_count", "total_rows", "warning_count", "source_count",
    "unknown_argument_count", "limit", "offset", "next_offset", "status_code",
    "prompt_tokens", "output_tokens", "total_tokens", "cached_tokens", "thought_tokens",
    "attempt", "request_number", "delay_ms", "original_chars", "payload_chars",
}
_LABELS = {"stage", "reason", "error_type", "error_code"}
_SOURCES = {"Insatsvara", "Products", "BOM", "Inbound_Log", "Production_Log", "Stickprov_Log"}


class _FileHandler(RotatingFileHandler):
    def handleError(self, record):
        # Avoid logging's default error reporter (traceback + record details).
        raise OSError("assistant_log_write_failed") from None


def close_log_file():
    """Release the file, e.g. when changing log destination in tests."""
    global _handler, _handler_path, _failure_reported
    with _LOCK:
        if _handler is not None:
            _handler.close()
        _handler, _handler_path, _failure_reported = None, None, False


def _metadata(fields):
    """Only operational metadata can reach the file; discard arbitrary payloads."""
    result = {}
    tool = fields.get("tool")
    tool = tool if isinstance(tool, str) else None
    if tool is not None:
        result["tool"] = tool if tool in SPECS or tool == "request_clarification" else "unknown"
    for key, value in fields.items():
        if key in _COUNTS and type(value) is int and value >= 0:
            result[key] = value
        elif key in ("finalizing", "truncated", "cache_hit", "partial") and type(value) is bool:
            result[key] = value
        elif key in _LABELS and isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", value):
            result[key] = value
        elif key == "argument_names" and isinstance(value, list):
            allowed = SPECS[tool][1] if tool in SPECS else {"question"} if tool == "request_clarification" else set()
            result[key] = sorted({entry for entry in value if isinstance(entry, str) and entry in allowed})
        elif key == "sources" and isinstance(value, list):
            result[key] = sorted({entry for entry in value if isinstance(entry, str) and entry in _SOURCES})
    return result


def error_metadata(exc):
    """Classify errors without persisting exception strings, tracebacks or locals."""
    # All emitted codes are fixed strings; exception text itself is never emitted.
    message = str(exc) if type(exc).__name__ == "AnalysisError" else ""
    categories = (
        ("Cykel", "bom_cycle"), ("Obligatoriska kolumner", "missing_columns"),
        ("Datakälla saknas", "missing_source"), ("Ogiltiga tal", "invalid_number"),
        ("Ogiltiga datum", "invalid_date"), ("Dubbla", "duplicate_id"),
        ("enhet", "missing_unit"), ("Enhet saknas", "missing_unit"),
        ("kostnad", "missing_cost"), ("kostnadsunderlag", "missing_cost"),
        ("Vikt/Pcs", "invalid_package_size"), ("parametr", "invalid_arguments"),
        ("Okänt analysverktyg", "unknown_tool"), ("gränsen", "budget_exceeded"),
        ("inget användbart svar", "invalid_model_response"), ("ogiltigt svar", "invalid_model_response"),
        ("följdfråga", "invalid_clarification"), ("Frågan måste", "invalid_prompt"),
    )
    code = next((code for text, code in categories if text in message), "analysis_error" if message else "unexpected_error")
    result = {"error_type": type(exc).__name__, "error_code": code}
    status = getattr(exc, "code", None)
    if type(status) is int:
        result["status_code"] = status
        if status == 504:
            result["error_code"] = "upstream_timeout"
        elif 500 <= status < 600:
            result["error_code"] = "upstream_server_error"
    return result


def log_event(event, request_id, **fields):
    """Write one JSON line. Logging failure must not interrupt an analysis."""
    global _handler, _handler_path, _failure_reported
    if event not in _EVENTS:
        return
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "event": event,
        "request_id": request_id if isinstance(request_id, str) and re.fullmatch(r"[a-f0-9]{12,32}", request_id) else "unknown",
        "pid": os.getpid(),
        **_metadata(fields),
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with _LOCK:
        # Cloud Run collects stderr; local files alone are ephemeral per instance.
        try:
            sys.stderr.write(line + "\n")
        except (OSError, ValueError):
            pass
        try:
            path = Path(os.getenv("ANALYTICS_LOG_PATH") or DEFAULT_LOG_PATH).expanduser().absolute()
            if _handler_path != path:
                close_log_file()
                _handler_path = path
            if _handler is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                _handler = _FileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
                _handler.setFormatter(logging.Formatter("%(message)s"))
            _handler.handle(logging.LogRecord("smartlager.assistant", logging.INFO, "", 0, line, (), None))
        except (OSError, ValueError):
            if not _failure_reported:
                _failure_reported = True
                try:
                    sys.stderr.write(json.dumps({"timestamp": record["timestamp"], "event": "log_write_failed", "request_id": record["request_id"]}) + "\n")
                except (OSError, ValueError):
                    pass
