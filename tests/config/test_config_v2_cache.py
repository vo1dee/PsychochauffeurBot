"""Tests for ConfigManager bounded read-through LRU cache and invalidation."""

from __future__ import annotations

import os
import tempfile
from unittest.mock import patch

import pytest
import pytest_asyncio

from config_v2 import manager as manager_mod
from config_v2.manager import ConfigManager
from config_v2.schema import ChatBehaviorConfig, GPTConfig, WeatherConfig


@pytest_asyncio.fixture
async def mgr():
    """Fresh ConfigManager backed by a temp SQLite DB."""
    path = tempfile.mktemp(suffix=".db")
    instance = await ConfigManager.create(path)
    yield instance
    await instance.close()
    manager_mod._instance = None
    if os.path.exists(path):
        os.unlink(path)


class TestConfigManagerCache:
    """Verify O(1) warm cache hits, isolation, LRU cap, and write invalidation."""

    @pytest.mark.asyncio
    async def test_warm_typed_hit_performs_zero_db_reads(self, mgr: ConfigManager) -> None:
        # Cold read populates cache
        cfg1 = await mgr.get_typed_config("-100", GPTConfig)
        assert cfg1.enabled is True

        # Subsequent reads must hit RAM cache with 0 DB calls and 0 model_validate calls
        with (
            patch.object(mgr.db, "get_module_config", wraps=mgr.db.get_module_config) as spy_db,
            patch.object(GPTConfig, "model_validate", wraps=GPTConfig.model_validate) as spy_validate,
        ):
            cfg2 = await mgr.get_typed_config("-100", GPTConfig)
            cfg3 = await mgr.get_typed_config("-100", GPTConfig)
            raw_copy = await mgr.get_resolved_raw("-100", "gpt")

        assert cfg2 is cfg1
        assert cfg3 is cfg1
        assert spy_db.await_count == 0
        assert spy_validate.call_count == 0

        # Mutating get_resolved_raw() dict copy must not corrupt cached model
        raw_copy["enabled"] = False
        assert (await mgr.get_typed_config("-100", GPTConfig)).enabled is True

    @pytest.mark.asyncio
    async def test_warm_raw_hit_performs_zero_db_reads_and_returns_copy(self, mgr: ConfigManager) -> None:
        await mgr.set_leaf("-100", "reactions", "enabled", True)
        raw1 = await mgr.get_raw_config("-100", "reactions")
        assert raw1["enabled"] is True

        with patch.object(mgr.db, "get_module_config", wraps=mgr.db.get_module_config) as spy_db:
            raw2 = await mgr.get_raw_config("-100", "reactions")

        assert spy_db.await_count == 0
        assert raw2 == raw1
        raw2["enabled"] = False
        assert (await mgr.get_raw_config("-100", "reactions"))["enabled"] is True

    @pytest.mark.asyncio
    async def test_invalidation_on_set_value_is_scoped_to_chat_and_module(self, mgr: ConfigManager) -> None:
        # Warm caches for two chats and two modules
        await mgr.get_typed_config("-100", GPTConfig)
        await mgr.get_typed_config("-200", GPTConfig)
        await mgr.get_typed_config("-100", WeatherConfig)

        # Write to (-100, gpt) should only invalidate (-100, gpt)
        await mgr.set_value("-100", "gpt", "enabled", False)

        with patch.object(mgr.db, "get_module_config", wraps=mgr.db.get_module_config) as spy_db:
            assert (await mgr.get_typed_config("-200", GPTConfig)).enabled is True
            assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "metric"
            assert spy_db.await_count == 0

        # (-100, gpt) was invalidated and reflects the new value
        updated = await mgr.get_typed_config("-100", GPTConfig)
        assert updated.enabled is False

    @pytest.mark.asyncio
    async def test_invalidation_on_set_leaf_and_reset_leaf(self, mgr: ConfigManager) -> None:
        cfg = await mgr.get_typed_config("-100", ChatBehaviorConfig)
        assert cfg.random_response_settings.enabled is False

        await mgr.set_leaf("-100", "chat_behavior", "random_response_settings.enabled", True)
        assert (await mgr.get_typed_config("-100", ChatBehaviorConfig)).random_response_settings.enabled is True

        await mgr.reset_leaf("-100", "chat_behavior", "random_response_settings.enabled")
        assert (await mgr.get_typed_config("-100", ChatBehaviorConfig)).random_response_settings.enabled is False

    @pytest.mark.asyncio
    async def test_invalidation_on_delete_override_and_module_and_chat_overrides(self, mgr: ConfigManager) -> None:
        await mgr.set_value("-100", "weather", "units", "imperial")
        await mgr.set_value("-100", "gpt", "enabled", False)
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "imperial"
        assert (await mgr.get_typed_config("-100", GPTConfig)).enabled is False

        await mgr.delete_override("-100", "weather", "units")
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "metric"

        await mgr.set_module_config("-100", "weather", {"units": "imperial"})
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "imperial"

        await mgr.delete_module_overrides("-100", "weather")
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "metric"

        await mgr.delete_chat_overrides("-100")
        assert (await mgr.get_typed_config("-100", GPTConfig)).enabled is True

    @pytest.mark.asyncio
    async def test_global_write_invalidates_all_chats_for_module(self, mgr: ConfigManager) -> None:
        await mgr.get_typed_config("-100", WeatherConfig)
        await mgr.get_typed_config("-200", WeatherConfig)
        await mgr.get_typed_config("-100", GPTConfig)

        await mgr.set_value("global", "weather", "units", "imperial")

        # Unrelated module remains cached
        with patch.object(mgr.db, "get_module_config", wraps=mgr.db.get_module_config) as spy_db:
            assert (await mgr.get_typed_config("-100", GPTConfig)).enabled is True
            assert spy_db.await_count == 0

        # Both chats pick up the new global default immediately
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "imperial"
        assert (await mgr.get_typed_config("-200", WeatherConfig)).units == "imperial"

    @pytest.mark.asyncio
    async def test_invalidation_on_import_chat_restore_backup_and_manual_invalidate(self, mgr: ConfigManager) -> None:
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "metric"
        backup_id = await mgr.create_backup("before_change")

        await mgr.import_chat("-100", {"modules": {"weather": {"units": "imperial"}}})
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "imperial"

        assert await mgr.restore_backup(backup_id) is True
        assert (await mgr.get_typed_config("-100", WeatherConfig)).units == "metric"

        # Manual invalidate_cache() forces a fresh DB read
        mgr.invalidate_cache("-100", "weather")
        with patch.object(mgr.db, "get_module_config", wraps=mgr.db.get_module_config) as spy_db:
            await mgr.get_typed_config("-100", WeatherConfig)
            assert spy_db.await_count == 2  # global + per-chat

    @pytest.mark.asyncio
    async def test_lru_eviction_enforces_max_cache_size(
        self, mgr: ConfigManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mgr, "_MAX_TYPED_CACHE", 2)

        await mgr.get_typed_config("-1", WeatherConfig)
        await mgr.get_typed_config("-2", WeatherConfig)
        # Touch -1 so -2 becomes LRU
        await mgr.get_typed_config("-1", WeatherConfig)
        await mgr.get_typed_config("-3", WeatherConfig)

        assert len(mgr._typed_cache) == 2
        assert ("-1", "weather") in mgr._typed_cache
        assert ("-3", "weather") in mgr._typed_cache
        assert ("-2", "weather") not in mgr._typed_cache
