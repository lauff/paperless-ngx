"""Adapter registry."""

from __future__ import annotations

import pytest

from sources.exceptions import UnknownAdapter
from sources.registry import AdapterRegistry
from sources.registry import registry as global_registry
from sources.testing.dummy import DummyAdapter


class OtherDummy(DummyAdapter):
    pass


class TestRegistry:
    def test_register_and_get(self) -> None:
        reg = AdapterRegistry()
        assert reg.register(DummyAdapter) is DummyAdapter
        assert reg.get("dummy") is DummyAdapter
        assert "dummy" in reg
        assert reg.keys() == ["dummy"]
        assert len(reg) == 1

    def test_usable_as_decorator(self) -> None:
        reg = AdapterRegistry()

        @reg.register
        class Deco(DummyAdapter):
            type_key = "deco"

        assert reg.get("deco") is Deco

    def test_register_twice_same_class_is_noop(self) -> None:
        reg = AdapterRegistry()
        reg.register(DummyAdapter)
        reg.register(DummyAdapter)
        assert len(reg) == 1

    def test_conflicting_key_is_rejected(self) -> None:
        reg = AdapterRegistry()
        reg.register(DummyAdapter)
        with pytest.raises(ValueError, match="already registered"):
            reg.register(OtherDummy)

    def test_unknown_key(self) -> None:
        with pytest.raises(UnknownAdapter):
            AdapterRegistry().get("nope")

    def test_rejects_non_adapters(self) -> None:
        reg = AdapterRegistry()
        with pytest.raises(TypeError):
            reg.register(object)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            reg.register("dummy")  # type: ignore[arg-type]

    def test_rejects_missing_type_key(self) -> None:
        class NoKey(DummyAdapter):
            type_key = ""

        with pytest.raises(ValueError, match="no type_key"):
            AdapterRegistry().register(NoKey)

    def test_unregister(self) -> None:
        reg = AdapterRegistry()
        reg.register(DummyAdapter)
        reg.unregister("dummy")
        reg.unregister("dummy")
        assert "dummy" not in reg

    def test_global_registry_does_not_contain_test_adapter(self) -> None:
        assert "dummy" not in global_registry
