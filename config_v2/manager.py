"""
New ConfigManager with typed accessor.

Usage:
    from config_v2.manager import get_config, config_manager

    # Get resolved config (global defaults + per-chat overrides merged)
    gpt = await get_config(chat_id, GPTConfig)
    gpt.command.temperature  # float, type-checked

    # Set a per-chat override
    await config_manager().set_value(chat_id, "gpt", "command", {...})

    # Set a global default
    await config_manager().set_value("global", "gpt", "command", {...})
"""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, ClassVar, TypeVar, cast

from pydantic import BaseModel

from config_v2.database import ConfigDB
from config_v2.schema import MODULE_REGISTRY

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class AuditActor:
    """Who is responsible for a config change (recorded in the audit ledger)."""

    source: str  # 'telegram' | 'web' | 'system'
    id: str | None = None
    username: str | None = None


SYSTEM_ACTOR = AuditActor("system")
WEB_ACTOR = AuditActor("web")


def telegram_actor(user: Any) -> AuditActor:
    """Build an AuditActor from a telegram.User (system actor if user is missing)."""
    if user is None:
        return SYSTEM_ACTOR
    username = getattr(user, "username", None) or getattr(user, "full_name", None)
    return AuditActor("telegram", str(user.id), username)


# Singleton
_instance: ConfigManager | None = None


def config_manager() -> ConfigManager:
    """Get the singleton ConfigManager."""
    assert _instance is not None, "ConfigManager not initialized — call await ConfigManager.create() first"
    return _instance


async def get_config(chat_id: str | int, model_class: type[T]) -> T:
    """
    Get resolved config for a chat.

    Merges global defaults → per-chat overrides → Pydantic defaults (for missing keys).
    Returns a fully populated Pydantic model instance.
    """
    return await config_manager().get_typed_config(str(chat_id), model_class)


class ConfigManager:
    """Manages config reads/writes through SQLite."""

    _MAX_SEEN_CHATS = 1024
    _MAX_TYPED_CACHE = 2048
    _MAX_RAW_CACHE = 2048
    _defaults_cache: ClassVar[dict[type[BaseModel], dict[str, Any]]] = {}

    def __init__(self, db: ConfigDB) -> None:
        self.db = db
        self._seen_chats: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._typed_cache: OrderedDict[tuple[str, str], BaseModel] = OrderedDict()
        self._raw_cache: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()

    @classmethod
    async def create(cls, db_path: str | None = None) -> ConfigManager:
        """Create and initialize the singleton ConfigManager."""
        global _instance
        from config_v2.database import DB_PATH

        db = ConfigDB(db_path or DB_PATH)
        await db.initialize()
        _instance = cls(db)

        # Ensure global defaults exist for all registered modules
        await _instance._ensure_global_defaults()

        # Prune rows for settings that were removed from the schema
        await _instance._cleanup_removed_settings()

        # Drop stored copies of defaults that were since changed in the schema
        await _instance._retire_stale_defaults()

        logger.info("ConfigManager v2 initialized")
        return _instance

    async def close(self) -> None:
        self._seen_chats.clear()
        self._typed_cache.clear()
        self._raw_cache.clear()
        await self.db.close()

    def _invalidate_cache(self, chat_id: str | None = None, module: str | None = None) -> None:
        """Invalidate cached config entries for a chat/module (or globally)."""
        if chat_id is None or chat_id in ("global", "*"):
            if module is None:
                self._typed_cache.clear()
                self._raw_cache.clear()
            else:
                for key in [k for k in self._typed_cache if k[1] == module]:
                    del self._typed_cache[key]
                for key in [k for k in self._raw_cache if k[1] == module]:
                    del self._raw_cache[key]
            return

        cid_str = str(chat_id)
        if module is not None:
            self._typed_cache.pop((cid_str, module), None)
            self._raw_cache.pop((cid_str, module), None)
        else:
            for key in [k for k in self._typed_cache if k[0] == cid_str]:
                del self._typed_cache[key]
            for key in [k for k in self._raw_cache if k[0] == cid_str]:
                del self._raw_cache[key]

    def invalidate_cache(self, chat_id: str | None = None, module: str | None = None) -> None:
        """Public helper to invalidate cached config entries."""
        self._invalidate_cache(chat_id, module)

    # ------------------------------------------------------------------
    # Typed config access (the main API)
    # ------------------------------------------------------------------
    async def get_typed_config(self, chat_id: str, model_class: type[T]) -> T:
        """
        Resolve config for a chat by merging:
        1. Pydantic defaults (from the model class)
        2. Global DB values (chat_id='global')
        3. Per-chat DB overrides (if chat_id != 'global')

        Returns a cached, read-only Pydantic model in O(1) RAM on warm hits.
        """
        chat_key = str(chat_id)
        module_key = self._model_to_key(model_class)
        cache_key = (chat_key, module_key)

        cached = self._typed_cache.get(cache_key)
        if cached is not None:
            self._typed_cache.move_to_end(cache_key)
            return cast(T, cached)

        # Cached Pydantic defaults dict (never mutated by _deep_merge)
        defaults = self._defaults_cache.get(model_class)
        if defaults is None:
            defaults = model_class().model_dump()
            self._defaults_cache[model_class] = defaults

        # Layer global values on top
        global_values = await self.db.get_module_config("global", module_key)
        merged = _deep_merge(defaults, global_values)

        # Layer per-chat overrides on top (if not requesting global itself)
        if chat_key != "global":
            chat_values = await self.db.get_module_config(chat_key, module_key)
            merged = _deep_merge(merged, chat_values)

        result = model_class.model_validate(merged)
        self._typed_cache[cache_key] = result
        self._typed_cache.move_to_end(cache_key)
        while len(self._typed_cache) > self._MAX_TYPED_CACHE:
            self._typed_cache.popitem(last=False)
        return result

    async def get_raw_config(self, chat_id: str, module: str) -> dict[str, Any]:
        """Get raw (unmerged) config values for a module in a chat (cached)."""
        chat_key = str(chat_id)
        cache_key = (chat_key, module)
        cached = self._raw_cache.get(cache_key)
        if cached is not None:
            self._raw_cache.move_to_end(cache_key)
            return deepcopy(cached)

        raw = await self.db.get_module_config(chat_key, module)
        self._raw_cache[cache_key] = deepcopy(raw)
        self._raw_cache.move_to_end(cache_key)
        while len(self._raw_cache) > self._MAX_RAW_CACHE:
            self._raw_cache.popitem(last=False)
        return raw

    async def get_resolved_raw(self, chat_id: str, module: str) -> dict[str, Any]:
        """Get merged config as a dict (global + per-chat)."""
        model_class = MODULE_REGISTRY.get(module)
        if not model_class:
            return {}
        obj = await self.get_typed_config(chat_id, model_class)
        return obj.model_dump()

    # ------------------------------------------------------------------
    # Write operations (all audited — see docs/adr/0002)
    # ------------------------------------------------------------------
    async def set_value(
        self,
        chat_id: str,
        module: str,
        key: str,
        value: Any,
        actor: AuditActor = SYSTEM_ACTOR,
    ) -> None:
        """Set a single config value for a chat (or 'global')."""
        chat_id = str(chat_id)
        old = await self.db.get_value(chat_id, module, key)
        await self.db.set_value(chat_id, module, key, value)
        self._invalidate_cache(chat_id, module)
        if old != value:
            await self._audit(chat_id, module, key, old, value, actor)

    async def set_module_config(
        self,
        chat_id: str,
        module: str,
        data: dict[str, Any],
        actor: AuditActor = SYSTEM_ACTOR,
    ) -> None:
        """Replace all config values for a module in a chat."""
        chat_id = str(chat_id)
        old_data = await self.db.get_module_config(chat_id, module)
        await self.db.set_module_config(chat_id, module, data)
        self._invalidate_cache(chat_id, module)
        for key in old_data.keys() | data.keys():
            old, new = old_data.get(key), data.get(key)
            if old != new:
                await self._audit(chat_id, module, key, old, new, actor)

    async def delete_override(
        self,
        chat_id: str,
        module: str,
        key: str,
        actor: AuditActor = SYSTEM_ACTOR,
    ) -> None:
        """Delete a per-chat override (reverts to global default)."""
        chat_id = str(chat_id)
        old = await self.db.get_value(chat_id, module, key)
        await self.db.delete_value(chat_id, module, key)
        self._invalidate_cache(chat_id, module)
        if old is not None:
            await self._audit(chat_id, module, key, old, None, actor)

    async def delete_module_overrides(self, chat_id: str, module: str, actor: AuditActor = SYSTEM_ACTOR) -> None:
        """Delete all overrides for a specific module (reverts to global)."""
        chat_id = str(chat_id)
        old_data = await self.db.get_module_config(chat_id, module)
        await self.db.delete_module_config(chat_id, module)
        self._invalidate_cache(chat_id, module)
        for key, old in old_data.items():
            await self._audit(chat_id, module, key, old, None, actor)

    async def delete_chat_overrides(self, chat_id: str, actor: AuditActor = SYSTEM_ACTOR) -> None:
        """Delete all overrides for a chat (reverts entirely to global)."""
        chat_id = str(chat_id)
        await self.db.delete_chat_config(chat_id)
        self._invalidate_cache(chat_id)
        await self._audit(chat_id, "*", "*", None, None, actor)

    # ------------------------------------------------------------------
    # Leaf-level access (dotted paths inside a module, used by /config UI)
    # ------------------------------------------------------------------
    async def get_effective_leaf(self, chat_id: str, module: str, path: str) -> Any:
        """Resolved (defaults + global + chat) value of one dotted-path setting."""
        resolved = await self.get_resolved_raw(str(chat_id), module)
        return _walk_path(resolved, path)

    async def has_leaf_override(self, chat_id: str, module: str, path: str) -> bool:
        """True if the chat has its own override for this dotted-path setting."""
        head, _, rest = path.partition(".")
        raw = await self.db.get_value(str(chat_id), module, head)
        if raw is None:
            return False
        return not rest or _walk_path(raw, rest, missing_ok=True) is not _MISSING

    async def set_leaf(
        self,
        chat_id: str,
        module: str,
        path: str,
        value: Any,
        actor: AuditActor = SYSTEM_ACTOR,
    ) -> None:
        """Set one setting by dotted path, creating a per-chat override."""
        chat_id = str(chat_id)
        old = await self.get_effective_leaf(chat_id, module, path)
        head, _, rest = path.partition(".")
        if not rest:
            await self.db.set_value(chat_id, module, head, value)
        else:
            blob = await self.db.get_value(chat_id, module, head) or {}
            if not isinstance(blob, dict):
                blob = {}
            _set_nested(blob, rest, value)
            await self.db.set_value(chat_id, module, head, blob)
        self._invalidate_cache(chat_id, module)
        if old != value:
            await self._audit(chat_id, module, path, old, value, actor)

    async def reset_leaf(
        self,
        chat_id: str,
        module: str,
        path: str,
        actor: AuditActor = SYSTEM_ACTOR,
    ) -> None:
        """Remove a per-chat override so the setting follows the global default again."""
        chat_id = str(chat_id)
        head, _, rest = path.partition(".")
        old = await self.db.get_value(chat_id, module, head)
        if old is None:
            return
        if not rest:
            await self.db.delete_value(chat_id, module, head)
            self._invalidate_cache(chat_id, module)
            await self._audit(chat_id, module, path, old, None, actor)
            return
        old_leaf = _pop_nested(old, rest)
        if old_leaf is _MISSING:
            return
        if old:
            await self.db.set_value(chat_id, module, head, old)
        else:
            await self.db.delete_value(chat_id, module, head)
        self._invalidate_cache(chat_id, module)
        await self._audit(chat_id, module, path, old_leaf, None, actor)

    async def _audit(
        self,
        chat_id: str,
        module: str,
        key: str,
        old: Any,
        new: Any,
        actor: AuditActor,
    ) -> None:
        await self.db.add_audit_entry(
            chat_id,
            module,
            key,
            old,
            new,
            actor_id=actor.id,
            actor_username=actor.username,
            source=actor.source,
        )

    async def ensure_chat(self, chat_id: str | int, chat_type: str, chat_name: str = "") -> None:
        """Ensure a chat exists in the DB without writing on every read."""
        key = str(chat_id)
        cached = self._seen_chats.get(key)
        if cached is not None:
            prev_type, prev_name = cached
            if prev_type == chat_type and (not chat_name or prev_name == chat_name):
                self._seen_chats.move_to_end(key)
                return

        await self.db.upsert_chat(key, chat_type, chat_name)
        stored_name = chat_name or (cached[1] if cached is not None else "")
        self._seen_chats[key] = (chat_type, stored_name)
        self._seen_chats.move_to_end(key)
        while len(self._seen_chats) > self._MAX_SEEN_CHATS:
            self._seen_chats.popitem(last=False)

    # ------------------------------------------------------------------
    # Backup / restore / export
    # ------------------------------------------------------------------
    async def create_backup(self, name: str, chat_id: str = "__full__") -> int:
        return await self.db.create_backup(name, chat_id)

    async def list_backups(self, chat_id: str | None = None) -> list[dict]:
        return await self.db.list_backups(chat_id)

    async def restore_backup(self, backup_id: int, actor: AuditActor = SYSTEM_ACTOR) -> bool:
        ok = await self.db.restore_backup(backup_id)
        if ok:
            self._seen_chats.clear()
            self._invalidate_cache()
            await self._audit("*", "*", "*", None, {"restored_backup": backup_id}, actor)
        return ok

    async def delete_backup(self, backup_id: int) -> None:
        await self.db.delete_backup(backup_id)

    async def export_chat(self, chat_id: str) -> dict[str, Any]:
        return await self.db.export_chat_json(chat_id)

    async def import_chat(self, chat_id: str, data: dict[str, Any], actor: AuditActor = SYSTEM_ACTOR) -> None:
        await self.db.import_chat_json(chat_id, data)
        self._seen_chats.pop(str(chat_id), None)
        self._invalidate_cache(str(chat_id))
        await self._audit(str(chat_id), "*", "*", None, {"imported": True}, actor)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _model_to_key(self, model_class: type[BaseModel]) -> str:
        """Find the module key for a Pydantic model class."""
        for key, cls in MODULE_REGISTRY.items():
            if cls is model_class:
                return key
        raise ValueError(f"Unknown config model: {model_class.__name__}")

    # Modules / keys deleted from the schema whose DB rows should be pruned.
    # Deliberately explicit (not "everything unknown") so rows belonging to
    # broken-but-fixable features (e.g. 'reactions') are left alone.
    _REMOVED_MODULES = ("video_send",)
    _REMOVED_KEYS = (
        ("gpt", "image_analysis"),
        # Inert dotted-key rows written by the old /random command bug
        ("gpt", "random_response_settings.enabled"),
    )

    async def _cleanup_removed_settings(self) -> None:
        """Delete (and audit) config rows orphaned by schema removals. Idempotent."""
        for module in self._REMOVED_MODULES:
            for row in await self.db.find_rows(module):
                await self.delete_override(row["chat_id"], module, row["key"])
        for module, key in self._REMOVED_KEYS:
            for row in await self.db.find_rows(module, key):
                await self.delete_override(row["chat_id"], module, key)

    # Old schema defaults that were copied into the DB (by _ensure_global_defaults or the
    # JSON migration) and would otherwise shadow the new defaults forever:
    # (module, key, {leaf: old_value}). The first leaf marks the blob as a stale copy;
    # only then are the listed leaves still equal to their old value removed.
    _STALE_DEFAULTS: tuple[tuple[str, str, dict[str, Any]], ...] = (
        (
            "gpt",
            "command",
            {
                "system_prompt": (
                    "You are a helpful assistant. Respond to user commands in a clear "
                    "and concise manner. If the user's request appears to be in Russian, "
                    "respond in Ukrainian instead. Do not reply in Russian under any "
                    "circumstance. You answer like a helpfull assistant and stick to the "
                    "point of the conversation. Keep your responses concise and relevant "
                    "to the conversation."
                ),
                "max_tokens": 1500,
            },
        ),
        (
            "gpt",
            "command",
            {
                "system_prompt": (
                    "You are a helpful assistant answering one-off questions sent with "
                    "the /ask command. Give a concise, direct answer: 1-3 short sentences "
                    "or a brief list. Skip preambles, disclaimers and follow-up questions "
                    "unless the user explicitly asks for detail. If the user's request "
                    "appears to be in Russian, respond in Ukrainian instead. Do not reply "
                    "in Russian under any circumstance."
                ),
            },
        ),
        (
            "gpt",
            "mention",
            {
                "system_prompt": (
                    "You are a helpful assistant who responds to mentions in group chats. "
                    "Keep your responses concise and relevant to the conversation. "
                    "If the user's request appears to be in Russian, respond in Ukrainian "
                    "instead. Do not reply in Russian under any circumstance."
                ),
            },
        ),
    )

    async def _retire_stale_defaults(self) -> None:
        """Remove (and audit) stored values equal to retired schema defaults. Idempotent."""
        for module, key, leaves in self._STALE_DEFAULTS:
            marker, marker_old = next(iter(leaves.items()))
            for row in await self.db.find_rows(module, key):
                blob = json.loads(row["value"])
                if not isinstance(blob, dict) or blob.get(marker) != marker_old:
                    continue
                for leaf, old_value in leaves.items():
                    if blob.get(leaf) == old_value:
                        await self.reset_leaf(row["chat_id"], module, f"{key}.{leaf}")
                logger.info("Retired stale %s.%s defaults for chat %s", module, key, row["chat_id"])

    async def _ensure_global_defaults(self) -> None:
        """Populate global defaults for any module that has no values yet."""
        for module_key, model_class in MODULE_REGISTRY.items():
            existing = await self.db.get_module_config("global", module_key)
            if not existing:
                defaults = model_class().model_dump()
                flat = _flatten_dict(defaults)
                await self.db.set_module_config("global", module_key, flat)
                self._invalidate_cache("global", module_key)
                logger.info("Populated global defaults for module: %s", module_key)


_MISSING = object()


def _walk_path(data: Any, path: str, missing_ok: bool = False) -> Any:
    """Follow a dotted path into nested dicts. Returns _MISSING/None when absent."""
    current = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING if missing_ok else None
        current = current[part]
    return current


def _set_nested(data: dict, path: str, value: Any) -> None:
    """Set a value at a dotted path, creating intermediate dicts."""
    parts = path.split(".")
    for part in parts[:-1]:
        nxt = data.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            data[part] = nxt
        data = nxt
    data[parts[-1]] = value


def _pop_nested(data: dict, path: str) -> Any:
    """Remove and return the value at a dotted path, pruning empty parents.

    Returns _MISSING if the path is absent.
    """
    parts = path.split(".")
    parents: list[dict] = []
    current = data
    for part in parts[:-1]:
        nxt = current.get(part)
        if not isinstance(nxt, dict):
            return _MISSING
        parents.append(current)
        current = nxt
    if parts[-1] not in current:
        return _MISSING
    value = current.pop(parts[-1])
    for parent, part in zip(reversed(parents), reversed(parts[:-1]), strict=True):
        if not parent[part]:
            del parent[part]
    return value


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge override into base. Override wins on conflicts."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        elif key in result and isinstance(result[key], list) and value == "":
            # Empty string stored in DB for a list field — treat as empty list
            result[key] = []
        else:
            result[key] = value
    return result


def _flatten_dict(d: dict, parent_key: str = "", sep: str = ".") -> dict:
    """Flatten nested dict: {'a': {'b': 1}} → {'a': {'b': 1}} (keep top-level nested)."""
    # For config storage, we keep the top-level keys as-is but store nested dicts as JSON
    # This preserves the structure for sub-models like GPTContextConfig
    return d
