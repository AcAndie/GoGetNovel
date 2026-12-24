"""sites — Tầng SiteAdapter cô lập logic từng trang web truyện theo domain."""
from __future__ import annotations

from gogetnovel.sites.base import DeclarativeAdapter, Fetcher, SiteAdapter
from gogetnovel.sites.registry import (
    AdapterMissingError,
    SiteRegistry,
    find_adapter,
    get_adapter,
    list_adapters,
    normalize_domain,
    register_adapter,
    reload_adapters,
)

__all__ = [
    "AdapterMissingError",
    "DeclarativeAdapter",
    "Fetcher",
    "SiteAdapter",
    "SiteRegistry",
    "find_adapter",
    "get_adapter",
    "list_adapters",
    "normalize_domain",
    "register_adapter",
    "reload_adapters",
]
