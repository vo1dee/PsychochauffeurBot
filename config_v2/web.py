"""
Web UI for config management — FastAPI + Jinja2 + HTMX.

Forms are generated dynamically from Pydantic schema metadata.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import logging
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import orjson
import uvicorn
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from config_v2 import stats
from config_v2.manager import WEB_ACTOR, config_manager
from config_v2.schema import MODULE_REGISTRY, get_module_label

logger = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"


class _ORJSONResponse(JSONResponse):
    """JSON response serialized via orjson without FastAPI's deprecated ORJSONResponse wrapper."""

    def render(self, content: Any) -> bytes:
        return orjson.dumps(content, option=orjson.OPT_NON_STR_KEYS)


app = FastAPI(title="Bot Config", default_response_class=_ORJSONResponse)
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Auth: HTTP Basic with CONFIG_WEB_USER / CONFIG_WEB_PASSWORD. Without a password set,
# only requests from the machine itself (loopback) are allowed.
# ---------------------------------------------------------------------------
AUTH_REALM = "Bot Config"


def _auth_credentials() -> tuple[str, str]:
    return os.getenv("CONFIG_WEB_USER", "admin"), os.getenv("CONFIG_WEB_PASSWORD", "")


def _is_loopback(host: str | None) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _basic_auth_ok(header: str | None, user: str, password: str) -> bool:
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    given_user, sep, given_password = decoded.partition(":")
    # Compare both parts every time so a wrong user and a wrong password take the same time
    user_ok = secrets.compare_digest(given_user.encode(), user.encode())
    password_ok = secrets.compare_digest(given_password.encode(), password.encode())
    return bool(sep) and user_ok and password_ok


@app.middleware("http")
async def require_auth(request: Request, call_next):
    user, password = _auth_credentials()
    if not password:
        if _is_loopback(request.client.host if request.client else None):
            return await call_next(request)
        return PlainTextResponse(
            "Config UI is locked: set CONFIG_WEB_PASSWORD to allow access from other machines.",
            status_code=403,
        )
    if _basic_auth_ok(request.headers.get("authorization"), user, password):
        return await call_next(request)
    return PlainTextResponse(
        "Authentication required.",
        status_code=401,
        headers={"WWW-Authenticate": f'Basic realm="{AUTH_REALM}", charset="UTF-8"'},
    )


# ---------------------------------------------------------------------------
# Template helpers
# ---------------------------------------------------------------------------
def _get_field_meta(model_class: type[BaseModel], field_name: str) -> dict[str, Any]:
    """Extract scope/widget/label metadata from a Pydantic field."""
    field_info = model_class.model_fields.get(field_name)
    if not field_info:
        return {}
    extra = field_info.json_schema_extra if isinstance(field_info.json_schema_extra, dict) else {}

    # Extract ge/le from pydantic metadata constraints
    ge_val = None
    le_val = None
    for m in field_info.metadata or []:
        if hasattr(m, "ge") and m.ge is not None:
            ge_val = m.ge
        if hasattr(m, "le") and m.le is not None:
            le_val = m.le

    return {
        "scope": extra.get("scope", "per_chat"),
        "widget": extra.get("widget", "text"),
        "label": extra.get("label", field_name.replace("_", " ").title()),
        "description": extra.get("description", ""),
        "choices": extra.get("choices"),
        "ge": ge_val,
        "le": le_val,
    }


def _build_form_fields(
    module_key: str,
    resolved: dict[str, Any],
    overrides: dict[str, Any],
    chat_id: str,
) -> list[dict[str, Any]]:
    """Build form field descriptors for the template."""
    model_class = MODULE_REGISTRY.get(module_key)
    if not model_class:
        return []

    fields = []
    for field_name in model_class.model_fields:
        meta = _get_field_meta(model_class, field_name)
        value = resolved.get(field_name)
        has_override = field_name in overrides

        # Skip per-chat fields when editing global, skip global-only fields when editing per-chat
        if chat_id != "global" and meta["scope"] == "global":
            continue

        # Hide 'enabled' field in per-chat mode — controlled by mode selector
        if field_name == "enabled" and chat_id != "global":
            continue

        # Sub-models (like GPTContextConfig) get special handling
        if isinstance(value, dict) and _is_sub_model(model_class, field_name):
            sub_fields = _build_sub_model_fields(
                module_key,
                field_name,
                value,
                overrides.get(field_name, {}),
                chat_id,
                model_class,
            )
            fields.append(
                {
                    "name": field_name,
                    "type": "sub_model",
                    "label": meta["label"] or field_name.replace("_", " ").title(),
                    "fields": sub_fields,
                    "has_override": has_override,
                }
            )
        else:
            fields.append(
                {
                    "name": field_name,
                    "value": value,
                    "has_override": has_override,
                    **meta,
                }
            )

    return fields


def _is_sub_model(model_class: type[BaseModel], field_name: str) -> bool:
    """Check if a field is a Pydantic sub-model."""
    annotation = model_class.model_fields[field_name].annotation
    try:
        return isinstance(annotation, type) and issubclass(annotation, BaseModel)
    except TypeError:
        return False


def _build_sub_model_fields(
    module_key: str,
    parent_name: str,
    values: dict[str, Any],
    overrides: dict[str, Any],
    chat_id: str,
    parent_model: type[BaseModel],
) -> list[dict[str, Any]]:
    """Build fields for a sub-model (e.g. GPTContextConfig)."""
    sub_model = parent_model.model_fields[parent_name].annotation
    if not (isinstance(sub_model, type) and issubclass(sub_model, BaseModel)):
        return []

    fields = []
    for field_name in sub_model.model_fields:
        meta = _get_field_meta(sub_model, field_name)
        value = values.get(field_name)
        has_override = field_name in overrides if isinstance(overrides, dict) else False

        fields.append(
            {
                "name": field_name,
                "value": value,
                "has_override": has_override,
                "parent": parent_name,
                **meta,
            }
        )

    return fields


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Main dashboard — list of chats + global config link."""
    mgr = config_manager()
    chats = await mgr.db.get_chats()
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "request": request,
            "chats": chats,
            "modules": list(MODULE_REGISTRY.keys()),
            "module_labels": {k: get_module_label(k) for k in MODULE_REGISTRY},
        },
    )


@app.get("/config/{chat_id}", response_class=HTMLResponse)
async def edit_config(request: Request, chat_id: str):
    """Edit config for a specific chat or global."""
    mgr = config_manager()

    is_global = chat_id == "global"
    chat = None
    if not is_global:
        chat = await mgr.db.get_chat(chat_id)

    modules_data = []
    for module_key in MODULE_REGISTRY:
        resolved = await mgr.get_resolved_raw(chat_id, module_key)
        overrides = await mgr.get_raw_config(chat_id, module_key) if not is_global else {}
        fields = _build_form_fields(module_key, resolved, overrides, chat_id)

        # Determine module mode for per-chat configs
        if is_global:
            mode = "global"
        elif overrides:
            # Has per-chat overrides
            mode = "enabled" if resolved.get("enabled", True) else "disabled"
        else:
            mode = "global"

        modules_data.append(
            {
                "key": module_key,
                "label": get_module_label(module_key),
                "fields": fields,
                "enabled": resolved.get("enabled", True),
                "mode": mode,
            }
        )

    return templates.TemplateResponse(
        request,
        "edit_config.html",
        {
            "request": request,
            "chat_id": chat_id,
            "chat": chat,
            "modules": modules_data,
            "is_global": is_global,
        },
    )


@app.post("/config/{chat_id}/module/{module_key}", response_class=HTMLResponse)
async def save_module(request: Request, chat_id: str, module_key: str):
    """Save a module's config (HTMX form submission)."""
    mgr = config_manager()
    form = await request.form()

    model_class = MODULE_REGISTRY.get(module_key)
    if not model_class:
        return HTMLResponse('<div class="alert error">Unknown module</div>', status_code=400)

    # Parse form data into nested dict
    data: dict[str, Any] = {}
    for key, value in form.items():
        if key.startswith("_"):
            continue

        # Handle nested keys: "command.temperature" → {"command": {"temperature": ...}}
        parts = key.split(".")
        parsed_value = _parse_form_value(value, model_class, parts)

        if len(parts) == 1:
            data[parts[0]] = parsed_value
        elif len(parts) == 2:
            if parts[0] not in data:
                data[parts[0]] = {}
            data[parts[0]][parts[1]] = parsed_value

    # Handle toggle checkboxes (unchecked = not in form data)
    _fill_missing_toggles(data, model_class, form, chat_id)

    await mgr.set_module_config(chat_id, module_key, data, actor=WEB_ACTOR)

    return HTMLResponse(
        f'<div class="alert success" id="save-status-{module_key}">Saved {get_module_label(module_key)}</div>'
    )


@app.post("/config/{chat_id}/module/{module_key}/reset", response_class=HTMLResponse)
async def reset_module(request: Request, chat_id: str, module_key: str):
    """Reset a per-chat module to global defaults (delete overrides)."""
    if chat_id == "global":
        return HTMLResponse('<div class="alert error">Cannot reset global config</div>', status_code=400)

    mgr = config_manager()
    await mgr.delete_module_overrides(chat_id, module_key, actor=WEB_ACTOR)

    return HTMLResponse(
        status_code=200,
        headers={"HX-Redirect": f"/config/{chat_id}"},
        content="",
    )


@app.post("/config/{chat_id}/module/{module_key}/mode")
async def set_module_mode(request: Request, chat_id: str, module_key: str):
    """Set module mode: global, enabled, or disabled (HTMX)."""
    mgr = config_manager()
    form = await request.form()
    mode = form.get("mode", "global")

    if chat_id == "global":
        return HTMLResponse('<div class="alert error">Cannot set mode on global config</div>', status_code=400)

    if mode == "global":
        # Remove all per-chat overrides — inherit from global
        await mgr.delete_module_overrides(chat_id, module_key, actor=WEB_ACTOR)
    elif mode == "disabled":
        # Remove config overrides, only store enabled=false
        await mgr.delete_module_overrides(chat_id, module_key, actor=WEB_ACTOR)
        await mgr.set_value(chat_id, module_key, "enabled", False, actor=WEB_ACTOR)
    elif mode == "enabled":
        # Ensure enabled=true is stored as per-chat override
        await mgr.set_value(chat_id, module_key, "enabled", True, actor=WEB_ACTOR)

    # Return full page redirect to refresh the form state
    return HTMLResponse(
        status_code=200,
        headers={"HX-Redirect": f"/config/{chat_id}"},
        content="",
    )


# ---------------------------------------------------------------------------
# Admin: users / chats / messages browser
# ---------------------------------------------------------------------------
@app.get("/admin", response_class=HTMLResponse)
async def admin_page(
    request: Request,
    tab: str = "users",
    page: int = 1,
    q: str = "",
    chat_id: str = "",
    user_id: str = "",
    only_commands: bool = False,
    only_gpt: bool = False,
):
    """Admin browser for bot data: users, chats and messages."""
    if tab not in ("users", "chats", "messages"):
        tab = "users"

    ctx: dict[str, Any] = {
        "request": request,
        "tab": tab,
        "q": q,
        "page": page,
        "chat_id": chat_id,
        "user_id": user_id,
        "only_commands": only_commands,
        "only_gpt": only_gpt,
        "db_error": None,
        "data": {"rows": [], "total": 0, "page": 1, "pages": 1},
        "chat_options": [],
    }

    try:
        if tab == "users":
            ctx["data"] = await stats.fetch_users(page=page, q=q)
        elif tab == "chats":
            ctx["data"] = await stats.fetch_chats(page=page, q=q)
        else:
            ctx["chat_options"] = await stats.fetch_chat_options()
            ctx["data"] = await stats.fetch_messages(
                page=page,
                chat_id=int(chat_id) if chat_id.lstrip("-").isdigit() else None,
                user_id=int(user_id) if user_id.lstrip("-").isdigit() else None,
                q=q,
                only_commands=only_commands,
                only_gpt=only_gpt,
            )
    except Exception as e:
        logger.error("Admin page query failed: %s", e, exc_info=True)
        ctx["db_error"] = str(e)

    return templates.TemplateResponse(request, "admin.html", ctx)


# ---------------------------------------------------------------------------
# Analytics dashboard
# ---------------------------------------------------------------------------
@app.get("/analytics", response_class=HTMLResponse)
async def analytics_page(request: Request, days: int = 30):
    """Analytics dashboard: activity, users, commands, events, errors, retention."""
    days = days if days in (7, 14, 30, 90, 180) else 30

    ctx: dict[str, Any] = {
        "request": request,
        "days": days,
        "db_error": None,
        "summary": {},
        "activity": [],
        "new_users": [],
        "hourly": [0] * 24,
        "weekday": [0] * 7,
        "top_chats": [],
        "top_users": [],
        "top_commands": [],
        "events": {"totals": [], "labels": [], "series": {}},
        "retention": {"table": [], "max_offset": 0},
    }

    try:
        ctx["summary"] = await stats.fetch_summary()
        ctx["activity"] = await stats.fetch_activity_series(days)
        ctx["new_users"] = await stats.fetch_new_users_series(days)
        ctx["hourly"] = await stats.fetch_hourly_histogram(days)
        ctx["weekday"] = await stats.fetch_weekday_histogram(days)
        ctx["top_chats"] = await stats.fetch_top_chats(days)
        ctx["top_users"] = await stats.fetch_top_users(days)
        ctx["top_commands"] = await stats.fetch_top_commands(days)
        ctx["events"] = await stats.fetch_bot_events(days)
        ctx["retention"] = await stats.fetch_retention()
    except Exception as e:
        logger.error("Analytics queries failed: %s", e, exc_info=True)
        ctx["db_error"] = str(e)

    # Error log parsing is file-based — works even if the DB is down
    ctx["errors"] = stats.parse_error_log(days=days)

    return templates.TemplateResponse(request, "analytics.html", ctx)


# ---------------------------------------------------------------------------
# Backup / Restore
# ---------------------------------------------------------------------------
@app.get("/backups", response_class=HTMLResponse)
async def backups_page(request: Request):
    mgr = config_manager()
    backups = await mgr.list_backups()
    chats = await mgr.db.get_chats()
    return templates.TemplateResponse(
        request,
        "backups.html",
        {
            "request": request,
            "backups": backups,
            "chats": chats,
        },
    )


@app.post("/backups/create")
async def create_backup(request: Request):
    form = await request.form()
    name = form.get("name", f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
    chat_id = form.get("chat_id", "__full__")
    mgr = config_manager()
    await mgr.create_backup(str(name), str(chat_id))
    return RedirectResponse("/backups", status_code=303)


@app.post("/backups/{backup_id}/restore")
async def restore_backup(backup_id: int):
    mgr = config_manager()
    ok = await mgr.restore_backup(backup_id, actor=WEB_ACTOR)
    if not ok:
        return HTMLResponse('<div class="alert error">Backup not found</div>', status_code=404)
    return RedirectResponse("/backups", status_code=303)


@app.post("/backups/{backup_id}/delete")
async def delete_backup(backup_id: int):
    mgr = config_manager()
    await mgr.delete_backup(backup_id)
    return RedirectResponse("/backups", status_code=303)


@app.get("/export/{chat_id}")
async def export_chat(chat_id: str):
    """Export a chat's config as JSON download."""
    mgr = config_manager()
    data = await mgr.export_chat(chat_id)
    return _ORJSONResponse(
        content=data,
        headers={"Content-Disposition": f'attachment; filename="config_{chat_id}.json"'},
    )


@app.post("/import/{chat_id}")
async def import_chat(chat_id: str, file: Annotated[UploadFile, File()]):
    """Import a chat's config from JSON file."""
    content = await file.read()
    data = orjson.loads(content)
    mgr = config_manager()
    await mgr.import_chat(chat_id, data, actor=WEB_ACTOR)
    return RedirectResponse(f"/config/{chat_id}", status_code=303)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _parse_form_value(value: Any, model_class: type[BaseModel], parts: list[str]) -> Any:
    """Parse a form string value into the correct Python type."""
    if isinstance(value, str):
        # Boolean
        if value.lower() in ("true", "on", "1"):
            return True
        if value.lower() in ("false", "off", "0", ""):
            # Check if the field is boolean
            if _field_is_bool(model_class, parts):
                return False

        # Try numeric
        try:
            if "." in value:
                return float(value)
            return int(value)
        except (ValueError, TypeError):
            pass

        # Try JSON (for lists, dicts)
        if value.startswith("[") or value.startswith("{"):
            try:
                return orjson.loads(value)
            except orjson.JSONDecodeError:
                pass

        # Tags (comma-separated)
        if "," in value and _field_is_list(model_class, parts):
            return [v.strip() for v in value.split(",") if v.strip()]

    return value


def _field_is_bool(model_class: type[BaseModel], parts: list[str]) -> bool:
    """Check if a field path points to a bool."""
    try:
        if len(parts) == 1:
            ann = model_class.model_fields[parts[0]].annotation
            return ann is bool
        elif len(parts) == 2:
            sub = model_class.model_fields[parts[0]].annotation
            if isinstance(sub, type) and issubclass(sub, BaseModel):
                ann = sub.model_fields[parts[1]].annotation
                return ann is bool
    except (KeyError, AttributeError):
        pass
    return False


def _field_is_list(model_class: type[BaseModel], parts: list[str]) -> bool:
    """Check if a field path points to a list."""
    try:
        if len(parts) == 1:
            ann = model_class.model_fields[parts[0]].annotation
            origin = getattr(ann, "__origin__", None)
            return origin is list
    except (KeyError, AttributeError):
        pass
    return False


def _fill_missing_toggles(data: dict, model_class: type[BaseModel], form: Any, chat_id: str = "global") -> None:
    """Fill in False for toggle fields not present in form data (unchecked checkboxes)."""
    for field_name, field_info in model_class.model_fields.items():
        extra = field_info.json_schema_extra if isinstance(field_info.json_schema_extra, dict) else {}
        # Mirror _build_form_fields: skip 'enabled' and global-only fields in per-chat mode
        if chat_id != "global" and field_name == "enabled":
            continue
        if chat_id != "global" and extra.get("scope") == "global":
            continue
        if extra.get("widget") == "toggle" and field_name not in data and field_name not in form:
            data[field_name] = False

        # Check sub-models too
        if _is_sub_model(model_class, field_name):
            sub_model = field_info.annotation
            if isinstance(sub_model, type) and issubclass(sub_model, BaseModel):
                for sub_field, sub_info in sub_model.model_fields.items():
                    sub_extra = sub_info.json_schema_extra if isinstance(sub_info.json_schema_extra, dict) else {}
                    full_key = f"{field_name}.{sub_field}"
                    if (
                        sub_extra.get("widget") == "toggle"
                        and sub_field not in data.get(field_name, {})
                        and full_key not in form
                    ):
                        if field_name not in data:
                            data[field_name] = {}
                        data[field_name][sub_field] = False


# ---------------------------------------------------------------------------
# Server entry point
# ---------------------------------------------------------------------------
async def start_background(
    host: str = "0.0.0.0",
    port: int = 8080,
) -> asyncio.Task:
    """Start the web config server as a background asyncio task."""
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    logger.info("Config web UI v2 started on http://%s:%s", host, port)
    if not _auth_credentials()[1]:
        logger.warning("CONFIG_WEB_PASSWORD is not set: the config web UI only accepts requests from localhost.")
    return task
