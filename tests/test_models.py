from __future__ import annotations

from gogetnovel.models import (
    CleanedChapter,
    FormattingRules,
    ImageRef,
    PageClassification,
    RunConfig,
    SiteProfile,
    StoryState,
)
from gogetnovel.settings import Settings


def test_site_profile_defaults_and_roundtrip() -> None:
    """Kiểm tra SiteProfile giá trị mặc định, version 3 và roundtrip serialization."""
    profile = SiteProfile(
        domain="example.com",
        content_selector="div.chapter",
        title_selector="h1",
    )
    assert profile.profile_version == 3
    assert profile.domain == "example.com"
    assert profile.is_usable() is True

    dumped = profile.model_dump()
    assert dumped["domain"] == "example.com"
    assert dumped["profile_version"] == 3

    reloaded = SiteProfile.model_validate(dumped)
    assert reloaded.domain == profile.domain
    assert reloaded.content_selector == profile.content_selector


def test_site_profile_v2_not_usable() -> None:
    """Profile v2 cũ phải có is_usable() == False để buộc học lại lên v3."""
    legacy_v2 = SiteProfile.model_validate({
        "domain": "legacy.com",
        "confidence": 0.95,
        "profile_version": 2,
        "content_selector": "div.old",
    })
    assert legacy_v2.profile_version == 2
    assert legacy_v2.is_usable() is False


def test_page_classification_roundtrip() -> None:
    """Kiểm tra PageClassification model."""
    cls_obj = PageClassification(
        page_type="index",
        story_title="Test Novel",
        first_chapter_url="https://example.com/ch1",
        confidence=0.9,
        reasoning="Start button found",
    )
    dumped = cls_obj.model_dump()
    restored = PageClassification.model_validate(dumped)
    assert restored.page_type == "index"
    assert restored.first_chapter_url == "https://example.com/ch1"
    assert restored.confidence == 0.9


def test_story_state_lifecycle() -> None:
    """Kiểm tra StoryState lưu trạng thái và đánh dấu hoàn thành."""
    state = StoryState(
        story_key="royalroad_rock_falls",
        start_url="https://royalroad.com/ch/1",
        chapter_count=10,
    )
    assert state.completed is False
    assert state.completed_at is None

    state.mark_completed("https://royalroad.com/ch/10")
    assert state.completed is True
    assert state.completed_at is not None
    assert state.completed_at_url == "https://royalroad.com/ch/10"

    dumped = state.model_dump()
    restored = StoryState.model_validate(dumped)
    assert restored.story_key == state.story_key
    assert restored.completed is True


def test_run_config_mode_defaults() -> None:
    """Kiểm tra RunConfig tự động suy ra các cờ theo Output Mode."""
    cfg_obs = RunConfig.create_for_mode("obsidian", "out_obs")
    assert cfg_obs.output_mode == "obsidian"
    assert cfg_obs.download_images is True
    assert cfg_obs.image_placeholder is False
    assert cfg_obs.fetch_metadata is True
    assert cfg_obs.output_dir == "out_obs"

    cfg_trans = RunConfig.create_for_mode("translate", "out_trans")
    assert cfg_trans.output_mode == "translate"
    assert cfg_trans.download_images is False
    assert cfg_trans.image_placeholder is True
    assert cfg_trans.fetch_metadata is False

    cfg_raw = RunConfig.create_for_mode("raw", "out_raw")
    assert cfg_raw.output_mode == "raw"
    assert cfg_raw.download_images is False
    assert cfg_raw.image_placeholder is False
    assert cfg_raw.fetch_metadata is False


def test_run_config_from_settings() -> None:
    """Kiểm tra khởi tạo RunConfig từ Settings."""
    settings = Settings()
    settings.output.mode = "translate"
    settings.paths.output_dir = "custom_vault"
    settings.scraper.max_chapters = 123

    cfg = RunConfig.from_settings(settings)
    assert cfg.output_mode == "translate"
    assert cfg.output_dir == "custom_vault"
    assert cfg.image_placeholder is True
    assert cfg.download_images is False
    assert cfg.max_chapters == 123


def test_cleaned_chapter_and_image_ref() -> None:
    """Kiểm tra DTO CleanedChapter và ImageRef."""
    img = ImageRef(
        original_url="https://example.com/map.png",
        local_path="images/0001_map.png",
        alt_text="World Map",
        position_marker="IMG_PLACEHOLDER_1",
        source_type="web",
    )
    chap = CleanedChapter(
        index=1,
        title="Chapter 1: Dawn",
        body_markdown="Paragraph one.\n\nParagraph two.",
        images=[img],
        source_url="https://example.com/ch1",
        metadata={"author": "Arthur"},
    )
    assert chap.index == 1
    assert chap.title == "Chapter 1: Dawn"
    assert len(chap.images) == 1
    assert chap.images[0].alt_text == "World Map"
    assert chap.metadata["author"] == "Arthur"


def test_formatting_rules_roundtrip_with_extra_fields() -> None:
    """Kiểm tra FormattingRules cho phép extra fields và roundtrip không mất dữ liệu."""
    raw = {
        "bold_italic": True,
        "hr_dividers": False,
        "custom_plugin_rule": "special_val",
        "nested_dict": {"foo": "bar"},
    }
    rules = FormattingRules.model_validate(raw)
    assert rules.bold_italic is True
    assert rules.hr_dividers is False
    assert rules.__pydantic_extra__["custom_plugin_rule"] == "special_val"

    dumped = rules.model_dump()
    assert dumped["custom_plugin_rule"] == "special_val"
    assert dumped["nested_dict"] == {"foo": "bar"}


def test_story_state_roundtrip_with_extra_fields() -> None:
    """Kiểm tra StoryState cho phép extra metadata và roundtrip đầy đủ."""
    raw = {
        "story_key": "novel_xyz",
        "start_url": "https://xyz.com/1",
        "extra_custom_tag": "fantasy",
        "total_words_estimated": 150000,
    }
    state = StoryState.model_validate(raw)
    assert state.story_key == "novel_xyz"
    assert state.__pydantic_extra__["extra_custom_tag"] == "fantasy"

    dumped = state.model_dump()
    assert dumped["total_words_estimated"] == 150000

    reloaded = StoryState.model_validate(dumped)
    assert reloaded.__pydantic_extra__["extra_custom_tag"] == "fantasy"
