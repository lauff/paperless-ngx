"""Registry of source adapters.

Adapter apps register their adapter class in ``AppConfig.ready``::

    from sources.registry import registry
    registry.register(LocalFolderAdapter)

The core looks adapters up by their ``type_key``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sources.exceptions import UnknownAdapter

if TYPE_CHECKING:
    from sources.adapters import SourceAdapter


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, type[SourceAdapter]] = {}

    def register(self, adapter_cls: type[SourceAdapter]) -> type[SourceAdapter]:
        """Register ``adapter_cls``. Usable as a class decorator.

        Registering the same class twice is a no-op (``ready()`` can run more
        than once in tests); a different class with the same key is an error.
        """
        from sources.adapters import SourceAdapter

        if not (
            isinstance(adapter_cls, type) and issubclass(adapter_cls, SourceAdapter)
        ):
            msg = f"{adapter_cls!r} is not a SourceAdapter subclass"
            raise TypeError(msg)
        key = getattr(adapter_cls, "type_key", None)
        if not key or not isinstance(key, str):
            msg = f"{adapter_cls.__name__} has no type_key"
            raise ValueError(msg)
        existing = self._adapters.get(key)
        if existing is not None and existing is not adapter_cls:
            msg = (
                f"Adapter type {key!r} is already registered by "
                f"{existing.__module__}.{existing.__qualname__}"
            )
            raise ValueError(msg)
        self._adapters[key] = adapter_cls
        return adapter_cls

    def unregister(self, key: str) -> None:
        self._adapters.pop(key, None)

    def get(self, key: str) -> type[SourceAdapter]:
        try:
            return self._adapters[key]
        except KeyError:
            raise UnknownAdapter(key) from None

    def keys(self) -> list[str]:
        return sorted(self._adapters)

    def __contains__(self, key: object) -> bool:
        return key in self._adapters

    def __len__(self) -> int:
        return len(self._adapters)


registry = AdapterRegistry()
