"""gogetnovel.learn — Thu thập mẫu, tạo DOM skeleton, ứng viên heuristic và kiểm chứng V1–V6."""
from __future__ import annotations

from gogetnovel.learn.candidates import (
    ContentCandidate,
    NextCandidate,
    SiteCandidates,
    TitleCandidate,
    find_content_candidates,
    find_next_candidates,
    find_raw_titles,
    find_repeated_lines,
    find_site_candidates,
    find_title_candidates,
)
from gogetnovel.learn.collect import (
    collect_site_bundle,
    extract_index_link_candidates,
    fetch_sample_chapters,
    get_domain_cache_dir,
    normalize_domain,
)
from gogetnovel.learn.skeleton import compress_dom_to_skeleton
from gogetnovel.learn.test_runner import (
    load_cached_samples,
    load_draft_profile,
    run_live_test,
    save_verified_profile,
    test_draft_profile,
)
from gogetnovel.learn.verify import RuleResult, VerificationResult, verify_site_profile

__all__ = [
    "ContentCandidate",
    "NextCandidate",
    "RuleResult",
    "SiteCandidates",
    "TitleCandidate",
    "VerificationResult",
    "collect_site_bundle",
    "compress_dom_to_skeleton",
    "extract_index_link_candidates",
    "fetch_sample_chapters",
    "find_content_candidates",
    "find_next_candidates",
    "find_raw_titles",
    "find_repeated_lines",
    "find_site_candidates",
    "find_title_candidates",
    "get_domain_cache_dir",
    "load_cached_samples",
    "load_draft_profile",
    "normalize_domain",
    "run_live_test",
    "save_verified_profile",
    "test_draft_profile",
    "verify_site_profile",
]
