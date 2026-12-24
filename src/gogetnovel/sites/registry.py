"""registry.py — Tự động phát hiện và tra cứu SiteAdapter theo domain."""
from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gogetnovel.sites.base import DeclarativeAdapter, SiteAdapter

logger = logging.getLogger(__name__)

_SKIP_FILENAMES = frozenset({"__init__.py", "base.py", "registry.py"})


def normalize_domain(domain_or_url: str) -> str:
    """Chuẩn hóa domain: chữ thường, bỏ scheme/path/port và tiền tố www."""
    text = domain_or_url.strip().lower()
    if "://" in text:
        text = urlparse(text).netloc
    elif "/" in text:
        text = text.split("/", 1)[0]

    if ":" in text:
        text = text.split(":", 1)[0]
    if text.startswith("www."):
        text = text[4:]
    return text.strip()


class AdapterMissingError(RuntimeError):
    """Báo lỗi khi domain chưa có SiteAdapter trong src/gogetnovel/sites/."""

    def __init__(self, domain: str, url: str = "") -> None:
        self.domain = normalize_domain(domain)
        self.url = url or domain
        target = self.url if "://" in self.url else f"https://{self.domain}"
        super().__init__(
            f"Domain '{self.domain}' chưa có SiteAdapter. "
            f"Hãy chạy Skill GoGetNovel hoặc lệnh: gogetnovel probe {target}"
        )


class SiteRegistry:
    """Kho đăng ký và tự động phát hiện SiteAdapter theo domain."""

    def __init__(
        self,
        package_dir: Path | None = None,
        package_name: str = "gogetnovel.sites",
    ) -> None:
        self.package_dir = package_dir or Path(__file__).resolve().parent
        self.package_name = package_name
        self._adapters: dict[str, type[SiteAdapter]] = {}
        self._discovered = False

    def register(self, adapter_cls: type[SiteAdapter]) -> type[SiteAdapter]:
        """Đăng ký một lớp SiteAdapter theo danh sách domains của nó."""
        for raw_domain in getattr(adapter_cls, "domains", ()) or ():
            dom = normalize_domain(str(raw_domain))
            if dom:
                self._adapters[dom] = adapter_cls
        return adapter_cls

    def _load_module_from_file(self, path: Path) -> Any:
        """Nạp module từ file .py, hỗ trợ cả tên file chứa dấu chấm (vd ln.hako.vn.py)."""
        is_default_pkg = (
            self.package_name == "gogetnovel.sites"
            and self.package_dir.resolve() == Path(__file__).resolve().parent.resolve()
        )
        if is_default_pkg and path.stem.isidentifier():
            return importlib.import_module(f"{self.package_name}.{path.stem}")

        safe_stem = path.stem.replace(".", "_")
        if is_default_pkg:
            mod_name = f"{self.package_name}._site_{safe_stem}"
        else:
            mod_name = f"_gogetnovel_ext_sites_{id(self)}_{safe_stem}"

        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot create module spec for {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
        return module

    def discover(self, *, force: bool = False) -> None:
        """Quét package_dir và tự động đăng ký mọi lớp con của SiteAdapter."""
        if self._discovered and not force:
            return
        if force:
            self._adapters.clear()

        if self.package_dir.is_dir():
            for path in sorted(self.package_dir.glob("*.py")):
                if path.name in _SKIP_FILENAMES or path.name.startswith("_"):
                    continue
                try:
                    module = self._load_module_from_file(path)
                except Exception as e:
                    logger.warning("[Registry] Không thể nạp adapter %s: %s", path.name, e)
                    continue

                for obj in vars(module).values():
                    if (
                        isinstance(obj, type)
                        and issubclass(obj, SiteAdapter)
                        and obj not in (SiteAdapter, DeclarativeAdapter)
                        and obj.__module__ == module.__name__
                        and getattr(obj, "domains", None)
                    ):
                        self.register(obj)

        self._discovered = True

    def get_class(self, url_or_domain: str) -> type[SiteAdapter] | None:
        """Tìm lớp adapter khớp với domain hoặc URL."""
        self.discover()
        dom = normalize_domain(url_or_domain)
        return self._adapters.get(dom)

    def find(self, url_or_domain: str) -> SiteAdapter | None:
        """Khởi tạo adapter khớp với domain hoặc URL; trả None nếu chưa có."""
        cls = self.get_class(url_or_domain)
        return cls() if cls is not None else None

    def get(self, url_or_domain: str) -> SiteAdapter:
        """Lấy adapter khớp với domain hoặc URL; thiếu thì raise AdapterMissingError."""
        adapter = self.find(url_or_domain)
        if adapter is None:
            dom = normalize_domain(url_or_domain)
            raise AdapterMissingError(dom, url_or_domain)
        return adapter

    def list_adapters(self) -> list[dict[str, Any]]:
        """Liệt kê thông tin tóm tắt của toàn bộ adapter đã đăng ký."""
        self.discover()
        seen_classes: set[type[SiteAdapter]] = set()
        items: list[dict[str, Any]] = []

        for cls in self._adapters.values():
            if cls in seen_classes:
                continue
            seen_classes.add(cls)
            domains = sorted({normalize_domain(d) for d in cls.domains if normalize_domain(d)})
            items.append({
                "name": cls.__name__,
                "domains": domains,
                "requires_playwright": bool(cls.requires_playwright),
                "supports_toc": cls.has_toc_support(),
                "language": cls.language,
                "module": cls.__module__,
            })

        items.sort(key=lambda item: item["domains"][0] if item["domains"] else item["name"])
        return items


_default_registry = SiteRegistry()


def register_adapter(adapter_cls: type[SiteAdapter]) -> type[SiteAdapter]:
    """Đăng ký một SiteAdapter vào registry mặc định."""
    return _default_registry.register(adapter_cls)


def get_adapter(url_or_domain: str) -> SiteAdapter:
    """Lấy adapter từ registry mặc định; thiếu sẽ raise AdapterMissingError."""
    return _default_registry.get(url_or_domain)


def find_adapter(url_or_domain: str) -> SiteAdapter | None:
    """Tìm adapter từ registry mặc định; trả None nếu chưa có."""
    return _default_registry.find(url_or_domain)


def list_adapters() -> list[dict[str, Any]]:
    """Liệt kê danh sách adapter trong registry mặc định."""
    return _default_registry.list_adapters()


def reload_adapters() -> None:
    """Quét lại và nạp lại toàn bộ adapter trong registry mặc định."""
    _default_registry.discover(force=True)


__all__ = [
    "AdapterMissingError",
    "SiteRegistry",
    "find_adapter",
    "get_adapter",
    "list_adapters",
    "normalize_domain",
    "register_adapter",
    "reload_adapters",
]
