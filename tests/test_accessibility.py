import os
import subprocess
import sys
from pathlib import Path

import pytest

from haydar.config import HaydarConfig
from haydar.search.hybrid import SearchResult
from haydar.ui.results import ResultItem
from haydar.ui.settings import SettingsWindow


@pytest.mark.parametrize("platform", ["offscreen", "windows"] if sys.platform == "win32" else ["offscreen"])
def test_search_window_accessibility_and_keyboard(platform, tmp_path):
    # A native Qt crash must fail this check without terminating the parent suite.
    env = dict(os.environ, QT_QPA_PLATFORM=platform, HAYDAR_HOME=str(tmp_path))
    checks = Path(__file__).with_name("qt_window_checks.py")
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "-s", str(checks)],
        env=env, capture_output=True, text=True, errors="replace", timeout=90,
    )
    assert run.returncode == 0, f"{platform} exited {run.returncode}: {run.stdout} {run.stderr}"


def test_result_item_accessibility(qtbot):
    result = SearchResult(
        file_path="/home/user/docs/test.txt",
        filename="test.txt",
        folder="/home/user/docs",
        snippet="This is a   test snippet \n with newlines",
        score=0.95,
        file_type=".txt",
        modified_time=0.0
    )

    item = ResultItem(result, "query")
    qtbot.addWidget(item)

    assert item.accessibleName() == "test.txt"
    assert "/home/user/docs" in item.accessibleDescription()
    # Check plain-text snippet flattening
    assert "test snippet with newlines" in item.accessibleDescription()

    # Check refresh in update_result
    new_result = SearchResult(
        file_path="/home/user/other/new.txt",
        filename="new.txt",
        folder="/home/user/other",
        snippet="another snippet",
        score=0.8,
        file_type=".txt",
        modified_time=0.0
    )
    item.update_result(new_result, "query")

    assert item.accessibleName() == "new.txt"
    assert "/home/user/other" in item.accessibleDescription()
    assert "another snippet" in item.accessibleDescription()


def test_settings_window_accessibility(qtbot, tmp_path):
    config = HaydarConfig(folders=[str(tmp_path)], initialized=True)
    settings = SettingsWindow(config)
    qtbot.addWidget(settings)

    # Check tab widget
    assert settings.tab_widget.accessibleName() == "Settings categories"

    # Check buttons
    assert settings.save_btn.accessibleName() == "Save settings"
    assert settings.cancel_btn.accessibleName() == "Cancel"
    assert settings.add_folder_btn.accessibleName() == "Add folder"
    assert settings.remove_folder_btn.accessibleName() == "Remove selected folder"

    # Check list
    assert settings.folders_list.accessibleName() == "Indexed folders"

    # Check line edits
    assert settings.hotkey_edit.accessibleName() == "Global hotkey"
    assert settings.model_edit.accessibleName() == "Embedding model"

    # Check spin boxes
    assert settings.debounce_spin.accessibleName() == "Search debounce"
    assert settings.limit_spin.accessibleName() == "Results limit"
    assert settings.chunk_size_spin.accessibleName() == "Chunk size"
    assert settings.chunk_overlap_spin.accessibleName() == "Chunk overlap"

    # Check slider
    assert settings.opacity_slider.accessibleName() == "Window opacity"

    # Check checkbox
    assert settings.always_on_top_check.accessibleName() == "Always on top"

    # Check plain text edit
    assert settings.excluded_edit.accessibleName() == "Excluded patterns"


def test_wcag_palette_contrast_measurements():
    from haydar.ui.theme import ThemeColors, contrast_ratio

    def _rgb(hex_str: str) -> tuple[int, int, int]:
        h = hex_str.lstrip("#")
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)

    surfaces = {
        "page": _rgb(ThemeColors.BG_PAGE),
        "card": _rgb(ThemeColors.BG_CARD),
        "deep": _rgb(ThemeColors.BG_DEEP),
    }
    fg_tokens = {
        "primary": _rgb(ThemeColors.TEXT_PRIMARY),
        "secondary": _rgb(ThemeColors.TEXT_SECONDARY),
        "muted": _rgb(ThemeColors.TEXT_MUTED),
        "accent_ink": _rgb(ThemeColors.ACCENT_INK),
        "keyword_ink": _rgb(ThemeColors.KEYWORD_INK),
        "error": _rgb(ThemeColors.ERROR),
        "warning": _rgb(ThemeColors.WARNING),
    }
    for surface_name, bg in surfaces.items():
        for fg_name, fg in fg_tokens.items():
            ratio = contrast_ratio(fg, bg)
            assert ratio >= 4.5, f"{fg_name} on {surface_name} = {ratio:.2f}:1 (< 4.5:1)"

    # Dark ink primary button text contrast must strongly exceed AA.
    assert contrast_ratio(_rgb(ThemeColors.PRIMARY_INK), _rgb(ThemeColors.PRIMARY_FILL)) >= 12.0
