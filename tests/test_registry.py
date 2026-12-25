"""Unit tests: ServiceRegistry — snapshots, hot reload, runtime metadata."""

from __future__ import annotations

import json

import pytest

from core.config import MCPServerConfig
from services.registry import ServerRecord, ServiceRegistry
from tests.conftest import DB_SERVER, FS_SERVER, GIT_SERVER, make_settings


class TestBasics:
    def test_init_from_configs(self):
        registry = ServiceRegistry([FS_SERVER, GIT_SERVER])
        assert [s.name for s in registry.snapshot()] == ["fs", "git"]  # sorted by name
        assert registry.get("fs") is FS_SERVER or registry.get("fs").url == FS_SERVER.url
        assert registry.get("missing") is None

    def test_from_settings(self):
        registry = ServiceRegistry.from_settings(make_settings())
        assert {s.name for s in registry.enabled_servers()} == {"fs", "git"}

    def test_enabled_filter(self):
        disabled = MCPServerConfig(name="db", url="http://db-mcp.internal/mcp", enabled=False)
        registry = ServiceRegistry([FS_SERVER, disabled])
        assert [s.name for s in registry.enabled_servers()] == ["fs"]
        assert len(registry.snapshot()) == 2

    async def test_upsert_add_and_replace(self):
        registry = ServiceRegistry()
        await registry.upsert(FS_SERVER)
        assert registry.get("fs") is not None

        updated = MCPServerConfig(name="fs", url="http://new-fs.internal/mcp")
        record = await registry.upsert(updated)
        assert str(record.url) == "http://new-fs.internal/mcp"

    async def test_upsert_preserves_runtime_metadata(self):
        registry = ServiceRegistry([FS_SERVER])
        registry.mark_success("fs", ["read_file"])
        await registry.upsert(MCPServerConfig(name="fs", url="http://new-fs.internal/mcp"))
        assert registry.get("fs").tools == ["read_file"]  # cache survived config change

    async def test_remove(self):
        registry = ServiceRegistry([FS_SERVER])
        assert await registry.remove("fs") is True
        assert await registry.remove("fs") is False


class TestReplaceAll:
    async def test_atomic_swap(self):
        registry = ServiceRegistry([FS_SERVER, GIT_SERVER])
        count = await registry.replace_all([DB_SERVER])
        assert count == 1
        assert [s.name for s in registry.snapshot()] == ["db"]

    async def test_duplicate_names_rejected_without_mutation(self):
        registry = ServiceRegistry([FS_SERVER])
        with pytest.raises(ValueError, match="Duplicate"):
            await registry.replace_all(
                [FS_SERVER, MCPServerConfig(name="fs", url="http://other.internal/mcp")]
            )
        # failed reload must not corrupt the previous generation
        assert [s.name for s in registry.snapshot()] == ["fs"]


class TestHotReload:
    async def test_reload_from_json_file(self, tmp_path):
        config = {
            "servers": [
                {"name": "alpha", "url": "http://alpha.internal/mcp"},
                {
                    "name": "beta",
                    "url": "http://beta.internal/mcp",
                    "headers": {"authorization": "Bearer x"},
                },
            ]
        }
        path = tmp_path / "servers.json"
        path.write_text(json.dumps(config), encoding="utf-8")

        registry = ServiceRegistry([FS_SERVER])
        count = await registry.reload_from_file(path)

        assert count == 2
        assert {s.name for s in registry.snapshot()} == {"alpha", "beta"}
        assert registry.get("beta").headers == {"authorization": "Bearer x"}

    async def test_reload_from_yaml_file(self, tmp_path):
        yaml = pytest.importorskip("yaml")  # PyYAML
        path = tmp_path / "servers.yaml"
        path.write_text(
            yaml.safe_dump({"servers": [{"name": "alpha", "url": "http://alpha.internal/mcp"}]}),
            encoding="utf-8",
        )

        registry = ServiceRegistry()
        count = await registry.reload_from_file(path)

        assert count == 1
        assert registry.get("alpha") is not None

    async def test_reload_keeps_cached_tools_for_unchanged_servers(self, tmp_path):
        path = tmp_path / "servers.json"
        path.write_text(
            json.dumps({"servers": [{"name": "fs", "url": str(FS_SERVER.url)}]}),
            encoding="utf-8",
        )

        registry = ServiceRegistry([FS_SERVER, GIT_SERVER])
        registry.mark_success("fs", ["read_file"])
        await registry.reload_from_file(path)

        assert registry.get("fs").tools == ["read_file"]  # cache preserved
        assert registry.get("git") is None  # removed by reload


class TestRuntimeMetadata:
    def test_mark_success_updates_cache_and_resets_failures(self):
        registry = ServiceRegistry([FS_SERVER])
        registry.mark_failure("fs")
        registry.mark_failure("fs")
        assert registry.get("fs").consecutive_failures == 2

        registry.mark_success("fs", ["read_file", "write_file"])
        record: ServerRecord = registry.get("fs")
        assert record.tools == ["read_file", "write_file"]
        assert record.consecutive_failures == 0
        assert record.last_success_at is not None

    def test_mark_failure_increments(self):
        registry = ServiceRegistry([FS_SERVER])
        assert registry.mark_failure("fs") == 1
        assert registry.mark_failure("fs") == 2
        assert registry.mark_failure("unknown") == 0
