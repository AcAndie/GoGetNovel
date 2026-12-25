"""probe — Tầng thăm dò cấu trúc web và kiểm chứng SiteAdapter chuẩn Anti-Ban."""
from __future__ import annotations

from gogetnovel.probe.collector import (
    detect_block_reason,
    get_probe_delay,
    get_probe_dir,
    probe_site,
)
from gogetnovel.probe.skeleton import compress_dom_to_skeleton
from gogetnovel.probe.verifier import (
    OfflineCacheMissError,
    OfflineProbeFetcher,
    verify_adapter,
    verify_all_adapters,
)

__all__ = [
    "OfflineCacheMissError",
    "OfflineProbeFetcher",
    "compress_dom_to_skeleton",
    "detect_block_reason",
    "get_probe_delay",
    "get_probe_dir",
    "probe_site",
    "verify_adapter",
    "verify_all_adapters",
]
