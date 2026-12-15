"""Safe Laboratory diagnostics; never serialize request bodies, exceptions or credentials."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import inspect
import json
import logging
import re
import time
import uuid

context = ContextVar("lab_context", default=None)
logger = logging.getLogger("gbot.lab")
ACTIONS = {"menu", "refresh", "stats", "shadow", "experiments", "exps", "reset", "start", "pause", "stop", "save", "unknown"}

def category(exc):
    state = getattr(exc, "sqlstate", None)
    if state == "42P01": return "database_missing_table"
    if state == "42501": return "database_permission"
    if state or type(exc).__module__.startswith(("psycopg", "psycopg_pool")): return "database_failure"
    code = getattr(exc, "code", "")
    if code in {"unreachable", "invalid_response", "invalid_json", "invalid_settings"}: return code
    status = getattr(exc, "status", getattr(exc, "status_code", None))
    return {401: "api_authentication", 403: "authorization", 404: "not_found", 400: "invalid_state", 422: "invalid_settings"}.get(status, "operation_failure")

@contextmanager
def scope(action, correlation_id=None):
    current = context.get()
    cid = correlation_id if correlation_id and re.fullmatch(r"[a-f0-9]{32}", correlation_id) else (current[0] if current else uuid.uuid4().hex)
    token = context.set((cid, action if action in ACTIONS else "unknown"))
    try: yield cid
    finally: context.reset(token)

def event(name, **fields):
    current = context.get()
    if not current: return
    data = {"event": name, "correlation_id": current[0], "action": current[1]}
    for key in ("http_status", "duration_ms", "exception_class", "error_category", "stage"):
        if key in fields: data[key] = fields[key]
    eid = fields.get("experiment_id")
    if isinstance(eid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", eid): data["experiment_id"] = eid
    logger.info(json.dumps(data, separators=(",", ":")))

async def callback(awaitable, action, cid):
    with scope(action, cid):
        return await awaitable

def traced(stage):
    def decorate(fn):
        @wraps(fn)
        async def async_fn(*args, **kwargs):
            start = time.monotonic()
            event("LAB_" + stage + "_OPERATION_STARTED", stage=stage.lower())
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:
                event("LAB_OPERATION_FAILED", stage=stage.lower(), exception_class=type(exc).__name__, error_category=category(exc), duration_ms=round((time.monotonic()-start)*1000, 2))
                raise
            event("LAB_" + stage + "_OPERATION_COMPLETED", stage=stage.lower(), duration_ms=round((time.monotonic()-start)*1000, 2))
            return result
        @wraps(fn)
        def sync_fn(*args, **kwargs):
            event("LAB_" + stage + "_OPERATION_STARTED", stage=stage.lower())
            try: result = fn(*args, **kwargs)
            except Exception as exc:
                event("LAB_OPERATION_FAILED", stage=stage.lower(), exception_class=type(exc).__name__, error_category=category(exc))
                raise
            event("LAB_" + stage + "_OPERATION_COMPLETED", stage=stage.lower())
            return result
        return async_fn if inspect.iscoroutinefunction(fn) else sync_fn
    return decorate
