# SPDX-License-Identifier: MIT
"""Shared pytest configuration and autouse fixtures."""

from __future__ import annotations

import sys
from collections.abc import Iterator

import pytest


@pytest.fixture
def sufficient_host_ram(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep mocked pod lifecycle tests independent of the test host's RAM."""
    monkeypatch.setattr("winpodx.utils.specs.detect_host_ram_gib", lambda: 32.0)


@pytest.fixture(autouse=True)
def _isolate_xdg_and_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
):
    """Redirect XDG_* and HOME to an isolated per-test directory."""
    root = tmp_path_factory.mktemp("winpodx_xdg")
    home = root / "home"
    config = root / "xdg_config"
    data = root / "xdg_data"
    cache = root / "xdg_cache"
    state = root / "xdg_state"
    runtime = root / "xdg_runtime"
    for directory in (home, config, data, cache, state, runtime):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))


def _drain_qt_deferred_deletes() -> None:
    if "PySide6.QtCore" not in sys.modules:
        return
    from PySide6.QtCore import QCoreApplication, QEvent, QThread

    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        return
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture(autouse=True)
def _restore_gui_theme_scheme(_isolate_xdg_and_home: None) -> Iterator[None]:
    """Undo any ``theme.rebuild()`` a test performed so file order cannot leak schemes."""
    theme = sys.modules.get("winpodx.gui.theme")
    before = theme.current_scheme() if theme is not None else None
    yield
    _drain_qt_deferred_deletes()
    theme = sys.modules.get("winpodx.gui.theme")
    if theme is None:
        return
    if before is None:
        before = theme.SCHEME_LIGHT
    if theme.current_scheme() != before:
        theme.rebuild(before)
