# SPDX-License-Identifier: MIT
"""Tests for the GUI "All apps" page: LibraryPageMixin, AppCrudMixin, app_dialog.

Complements (does NOT duplicate):
  - ``test_library_filter_reentrancy.py`` — the ``_filter_apps`` guard only.
  - ``test_app.py`` — ``_on_batch_remove`` / ``_on_batch_hide`` /
    ``_restore_deleted_slugs`` / ``set_custom_icon`` / ``preserve_app_icon``
    against ``core.app`` state.

Two harness flavours, both per the ``test_main_window_bringup.py`` pattern:
  1. ``_LogicHarness`` — a bare host mixing in ``LibraryPageMixin`` with only
     the attributes the pure-logic methods read. No QApplication.
  2. ``_PageHarness`` — a real ``QWidget`` mixing in both page mixins, used
     only where an actual widget tree is the thing under test. Nothing is
     ever shown and no event loop is ``exec()``-ed.

Every outward call (discovery, desktop entries, sessions, dialogs) is stubbed;
XDG roots come from the autouse ``conftest`` isolation fixture.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QWidget  # noqa: E402

from winpodx.core.app import AppInfo  # noqa: E402
from winpodx.gui._main_window_apps import AppCrudMixin  # noqa: E402
from winpodx.gui._main_window_library import LibraryPageMixin  # noqa: E402

# ----- fixtures / helpers -------------------------------------------------


def _app(
    name: str,
    full_name: str = "",
    *,
    categories: list[str] | None = None,
    hidden: bool = False,
    source: str = "user",
) -> AppInfo:
    return AppInfo(
        name=name,
        full_name=full_name or name.title(),
        executable=f"C:\\{name}.exe",
        categories=list(categories or []),
        hidden=hidden,
        source=source,
    )


class _StubLabel:
    """QLabel stand-in recording setText / setVisible."""

    def __init__(self, text: str = "") -> None:
        self._text = text
        self.visible = True

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:  # noqa: N802 - Qt signature
        self._text = text

    def setVisible(self, visible: bool) -> None:  # noqa: N802 - Qt signature
        self.visible = bool(visible)


class _StubButton(_StubLabel):
    """QPushButton stand-in with the checkable/enabled surface the mixin uses."""

    def __init__(self, text: str = "", *, checked: bool = False) -> None:
        super().__init__(text)
        self.checked = checked
        self.enabled = True

    def isChecked(self) -> bool:  # noqa: N802 - Qt signature
        return self.checked

    def setChecked(self, value: bool) -> None:  # noqa: N802 - Qt signature
        self.checked = bool(value)

    def setEnabled(self, value: bool) -> None:  # noqa: N802 - Qt signature
        self.enabled = bool(value)


class _StubLineEdit:
    def __init__(self, text: str = "") -> None:
        self._text = text

    def text(self) -> str:
        return self._text

    def setText(self, value: str) -> None:  # noqa: N802 - Qt signature
        self._text = value


class _LogicHarness(LibraryPageMixin):
    """Bare host exposing only what the pure-logic library methods read.

    ``_visible_apps`` / ``_hidden_count`` / ``_filter_apps`` / ``_apps_by_names``
    / ``_running_display_name`` / ``_grid_cols`` / ``_refresh_hidden_button``
    run for real; the three widget-building collaborators record instead.
    """

    def __init__(self, apps: list[AppInfo], *, show_hidden: bool = False) -> None:
        self.apps = list(apps)
        self._show_hidden = show_hidden
        self._active_category = ""
        self.app_count_label = _StubLabel()
        self.btn_show_hidden = _StubButton()
        self.search_box = _StubLineEdit()
        self.populated: list[list[AppInfo]] = []
        self.launcher_sections: list[list[AppInfo]] = []
        self.command_queries: list[str] = []

    def _refresh_commands(self, q: str) -> None:
        self.command_queries.append(q)

    def _refresh_launcher_sections(self, filtered: list[AppInfo]) -> None:
        self.launcher_sections.append(list(filtered))

    def _populate_app_view(self, apps: list[AppInfo]) -> None:
        self.populated.append(list(apps))

    def names(self) -> list[str]:
        return [a.name for a in self.populated[-1]]


# ----- search / filter algorithm -----------------------------------------


def test_filter_matches_short_name_and_display_name() -> None:
    h = _LogicHarness([_app("word", "Microsoft Word"), _app("calc", "Calculator")])

    h._filter_apps("micro")  # matches full_name only
    assert h.names() == ["word"]

    h._filter_apps("calc")  # matches short name only
    assert h.names() == ["calc"]


def test_filter_is_case_insensitive_and_lowercases_the_command_query() -> None:
    h = _LogicHarness([_app("word", "Microsoft Word")])
    h._filter_apps("WORD")
    assert h.names() == ["word"]
    # _refresh_commands always receives the LOWERCASED query.
    assert h.command_queries == ["word"]


def test_filter_no_match_populates_an_empty_view() -> None:
    h = _LogicHarness([_app("word"), _app("calc")])
    h._filter_apps("nothing-here")
    assert h.names() == []


def test_filter_intersects_search_with_the_active_category() -> None:
    h = _LogicHarness(
        [
            _app("word", "Microsoft Word", categories=["Office"]),
            _app("excel", "Microsoft Excel", categories=["Office"]),
            _app("gimp", "Microsoft Paint-alike", categories=["Graphics"]),
        ]
    )
    h._active_category = "Office"
    h._filter_apps("microsoft")
    assert h.names() == ["word", "excel"]  # Graphics entry dropped by category


def test_filter_excludes_hidden_apps_until_the_toggle_is_on() -> None:
    h = _LogicHarness([_app("word"), _app("shim", hidden=True)])

    h._filter_apps("")
    assert h.names() == ["word"]

    h._show_hidden = True
    h._filter_apps("")
    assert h.names() == ["word", "shim"]


def test_filter_feeds_the_same_filtered_list_to_the_launcher_sections() -> None:
    h = _LogicHarness([_app("word", "Microsoft Word"), _app("calc", "Calculator")])
    h._filter_apps("word")
    assert [a.name for a in h.launcher_sections[-1]] == ["word"]


def test_filter_count_label_reports_shown_and_total() -> None:
    h = _LogicHarness([_app("word"), _app("calc"), _app("shim", hidden=True)])
    h._filter_apps("word")
    # tr() may translate the sentence, but both numbers must be in it: 1 of 3.
    assert "1" in h.app_count_label.text()
    assert "3" in h.app_count_label.text()


def test_visible_apps_and_hidden_count_track_the_toggle() -> None:
    apps = [_app("a"), _app("b", hidden=True), _app("c", hidden=True)]
    h = _LogicHarness(apps)
    assert [a.name for a in h._visible_apps()] == ["a"]
    assert h._hidden_count() == 2

    h._show_hidden = True
    assert [a.name for a in h._visible_apps()] == ["a", "b", "c"]


def test_refresh_hidden_button_hides_itself_when_nothing_is_hidden() -> None:
    h = _LogicHarness([_app("a")])
    h._refresh_hidden_button()
    assert h.btn_show_hidden.visible is False


def test_refresh_hidden_button_shows_the_hidden_count() -> None:
    h = _LogicHarness([_app("a"), _app("b", hidden=True), _app("c", hidden=True)])
    h._refresh_hidden_button()
    assert h.btn_show_hidden.visible is True
    assert "2" in h.btn_show_hidden.text()


def test_on_toggle_hidden_adopts_the_button_state_and_refilters() -> None:
    h = _LogicHarness([_app("a"), _app("b", hidden=True)])
    h.btn_show_hidden.setChecked(True)

    h._on_toggle_hidden()

    assert h._show_hidden is True
    assert h.names() == ["a", "b"]  # the rebuild ran with hidden included


def test_set_category_rechecks_chips_and_refilters() -> None:
    h = _LogicHarness([_app("word", categories=["Office"]), _app("gimp", categories=["Graphics"])])
    all_chip = _StubButton("All", checked=True)
    office_chip = _StubButton("Office")
    graphics_chip = _StubButton("Graphics")
    h._category_btns = [all_chip, office_chip, graphics_chip]

    h._set_category("Office")

    assert h._active_category == "Office"
    assert (all_chip.checked, office_chip.checked, graphics_chip.checked) == (False, True, False)
    assert h.names() == ["word"]


def test_set_category_back_to_all_rechecks_the_all_chip() -> None:
    h = _LogicHarness([_app("word", categories=["Office"]), _app("gimp", categories=["Graphics"])])
    all_chip = _StubButton("All")
    office_chip = _StubButton("Office", checked=True)
    h._category_btns = [all_chip, office_chip]

    h._set_category("")

    assert all_chip.checked is True
    assert office_chip.checked is False
    assert h.names() == ["word", "gimp"]


def test_set_category_keeps_the_overflow_chip_lit_for_a_collapsed_category() -> None:
    h = _LogicHarness([_app("vlc", categories=["Video"])])
    all_chip = _StubButton("All", checked=True)
    more_chip = _StubButton("+3 more")
    h._category_btns = [all_chip, more_chip]
    h._category_more_btn = more_chip
    h._overflow_categories = ["Video", "Network"]

    h._set_category("Video")
    assert more_chip.checked is True  # active filter lives inside the overflow menu

    h._set_category("")
    assert more_chip.checked is False


def test_apps_by_names_preserves_request_order_and_drops_unknowns() -> None:
    h = _LogicHarness([])
    candidates = [_app("a"), _app("b"), _app("c")]
    picked = h._apps_by_names(["c", "ghost", "a"], candidates)
    assert [a.name for a in picked] == ["c", "a"]


def test_running_display_name_prefers_a_known_app_then_cleans_the_stem() -> None:
    h = _LogicHarness([_app("word", "Microsoft Word")])
    assert h._running_display_name("word") == "Microsoft Word"
    # Unknown stem: strip the UWP prefix, cut at "_", de-dash, title-case.
    assert h._running_display_name("winpodx-uwp-sticky-notes_8wek") == "Sticky Notes"
    assert h._running_display_name("solitaire") == "Solitaire"


def test_grid_cols_is_clamped_between_three_and_six() -> None:
    class _W:
        def __init__(self, w: int) -> None:
            self._w = w

        def width(self) -> int:
            return self._w

    h = _LogicHarness([])
    h.pages = _W(200)  # far too narrow -> floor
    assert h._grid_cols() == 3
    h.pages = _W(4000)  # far too wide -> ceiling
    assert h._grid_cols() == 6
    h.pages = _W(640)  # 640 // 128 == 5
    assert h._grid_cols() == 5


def test_grid_cols_falls_back_to_the_default_width_without_a_pages_widget() -> None:
    h = _LogicHarness([])
    assert h._grid_cols() == 6  # (1100 - 320) // 128 == 6


def test_reflow_library_only_refilters_when_the_column_count_changed() -> None:
    class _W:
        def __init__(self, w: int) -> None:
            self._w = w

        def width(self) -> int:
            return self._w

    h = _LogicHarness([_app("a")])
    h._view_mode = "grid"
    h.pages = _W(640)
    h._current_grid_cols = 5

    h._reflow_library()
    assert h.populated == []  # unchanged column count -> no rebuild

    h.pages = _W(768)  # 768 // 128 == 6, differs from 5
    h._reflow_library()
    assert len(h.populated) == 1


def test_reflow_library_is_a_noop_in_list_view() -> None:
    h = _LogicHarness([_app("a")])
    h._view_mode = "list"
    h._current_grid_cols = 1  # would differ if it were consulted
    h._reflow_library()
    assert h.populated == []


# ----- app_dialog: name validation is the file-write gate ----------------


@pytest.mark.parametrize(
    "name",
    [
        "../etc/passwd",
        "..",
        "../../root",
        "a/b",
        "/absolute",
        "with space",
        "semi;colon",
        "dot.name",
        "",
        "évil",
        "null\x00byte",
    ],
)
def test_validate_app_name_rejects_anything_outside_the_slug_charset(name: str) -> None:
    from winpodx.gui.app_dialog import _validate_app_name

    assert _validate_app_name(name) is False


@pytest.mark.parametrize("name", ["word", "vs_code", "app-2024", "A1", "_", "-"])
def test_validate_app_name_accepts_safe_slugs(name: str) -> None:
    from winpodx.gui.app_dialog import _validate_app_name

    assert _validate_app_name(name) is True


@pytest.mark.parametrize("name", ["../etc/passwd", "../../root", "a/b", "..", ""])
def test_save_app_profile_refuses_traversal_names_before_touching_disk(name: str) -> None:
    from winpodx.gui.app_dialog import save_app_profile
    from winpodx.utils.paths import data_dir

    payload = {"name": name, "full_name": "X", "executable": "C:\\x.exe"}
    with pytest.raises(ValueError):
        save_app_profile(payload)
    # Nothing was created anywhere: not the apps root, not a sibling of it.
    assert not (data_dir() / "apps").exists()
    assert not (data_dir().parent / "passwd").exists()
    assert not (data_dir().parent / "etc").exists()


def test_save_app_profile_round_trips_every_field_for_a_safe_name() -> None:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - py39/py310
        import tomli as tomllib

    from winpodx.gui.app_dialog import save_app_profile
    from winpodx.utils.paths import data_dir

    data = {
        "name": "word",
        "full_name": "Microsoft Word",
        "executable": "C:\\Program Files\\Word\\winword.exe",
        "categories": ["Office", "WordProcessor"],
        "mime_types": ["application/msword"],
    }
    path = save_app_profile(data)

    assert path == data_dir() / "apps" / "word" / "app.toml"
    written = tomllib.loads(path.read_text(encoding="utf-8"))
    assert written["name"] == "word"
    assert written["full_name"] == "Microsoft Word"
    assert written["executable"] == "C:\\Program Files\\Word\\winword.exe"
    assert written["categories"] == ["Office", "WordProcessor"]
    assert written["mime_types"] == ["application/msword"]


def test_delete_app_profile_refuses_a_traversal_name() -> None:
    from winpodx.gui.app_dialog import delete_app_profile
    from winpodx.utils.paths import data_dir

    victim = data_dir() / "apps" / "word"
    victim.mkdir(parents=True)
    (victim / "app.toml").write_text('name = "word"\n', encoding="utf-8")

    assert delete_app_profile("../apps") is False
    assert delete_app_profile("word/../word") is False
    assert victim.exists()  # nothing was removed


def test_delete_app_profile_reports_false_for_an_unknown_slug() -> None:
    from winpodx.gui.app_dialog import delete_app_profile

    assert delete_app_profile("nosuchapp") is False


def test_preserve_app_icon_refuses_a_traversal_destination() -> None:
    from winpodx.gui.app_dialog import preserve_app_icon
    from winpodx.utils.paths import data_dir

    src = data_dir() / "src.svg"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("<svg/>", encoding="utf-8")

    preserve_app_icon(str(src), "../escape")

    assert not (data_dir().parent / "escape").exists()
    assert not (data_dir() / "apps").exists()


def test_preserve_app_icon_ignores_an_unsupported_extension() -> None:
    from winpodx.gui.app_dialog import preserve_app_icon
    from winpodx.utils.paths import data_dir

    src = data_dir() / "src.gif"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("gif", encoding="utf-8")
    (data_dir() / "apps" / "word").mkdir(parents=True)

    preserve_app_icon(str(src), "word")

    assert list((data_dir() / "apps" / "word").iterdir()) == []


def test_preserve_app_icon_does_not_clobber_an_existing_icon() -> None:
    from winpodx.gui.app_dialog import preserve_app_icon
    from winpodx.utils.paths import data_dir

    src = data_dir() / "new.svg"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("<svg>new</svg>", encoding="utf-8")
    dest = data_dir() / "apps" / "word"
    dest.mkdir(parents=True)
    (dest / "icon.png").write_text("existing", encoding="utf-8")

    preserve_app_icon(str(src), "word")

    assert not (dest / "icon.svg").exists()
    assert (dest / "icon.png").read_text(encoding="utf-8") == "existing"


def test_set_custom_icon_overwrites_even_when_a_discovered_twin_exists() -> None:
    from winpodx.gui.app_dialog import set_custom_icon
    from winpodx.utils.paths import data_dir

    (data_dir() / "discovered" / "word").mkdir(parents=True)
    (data_dir() / "discovered" / "word" / "icon.svg").write_text("<svg/>", encoding="utf-8")
    src = data_dir() / "pick.svg"
    src.write_text("<svg>picked</svg>", encoding="utf-8")

    assert set_custom_icon(str(src), "word") is True
    # preserve_app_icon would have SKIPPED here; a deliberate pick must not.
    written = (data_dir() / "apps" / "word" / "icon.svg").read_text(encoding="utf-8")
    assert written == "<svg>picked</svg>"


def test_executable_shape_warning_accepts_windows_paths() -> None:
    from winpodx.gui.app_dialog import AppProfileDialog

    warn = AppProfileDialog._executable_shape_warning
    assert warn("C:\\Program Files\\App\\app.exe") == ""
    assert warn("d:\\tools\\thing.EXE") == ""
    assert warn("\\\\server\\share\\app.exe") == ""


def test_executable_shape_warning_flags_non_windows_and_non_exe_paths() -> None:
    from winpodx.gui.app_dialog import AppProfileDialog

    warn = AppProfileDialog._executable_shape_warning
    assert warn("") != ""  # empty
    assert warn("   ") != ""  # whitespace-only is still empty
    assert warn("/usr/bin/gimp") != ""  # POSIX path
    assert warn("C:\\tools\\run.bat") != ""  # not .exe


# ----- app_dialog: the ".." guard also blocks the icon writers ------------


@pytest.mark.parametrize("name", ["../etc", "..", "a/b", ""])
def test_set_custom_icon_refuses_traversal_destinations(name: str) -> None:
    from winpodx.gui.app_dialog import set_custom_icon
    from winpodx.utils.paths import data_dir

    src = data_dir() / "pick.png"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("png", encoding="utf-8")

    assert set_custom_icon(str(src), name) is False
    assert not (data_dir() / "apps").exists()


# ----- Qt-backed surface --------------------------------------------------


def _ensure_qapp():
    """Return a QApplication, creating one if needed."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _pump(predicate, timeout: float = 3.0) -> bool:
    """Spin the event loop until ``predicate()`` or ``timeout``. Never sleeps."""
    from PySide6.QtWidgets import QApplication

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        QApplication.processEvents()
    return predicate()


def _shown(widget) -> bool:
    """True when a widget is not explicitly hidden.

    ``isVisible()`` is always False here because nothing is ever mapped to a
    screen, so it can't distinguish an explicit ``setVisible(False)``.
    """
    return not widget.isHidden()


class _PageHarness(LibraryPageMixin, AppCrudMixin, QWidget):
    """Real-widget host: the two page mixins over a QWidget.

    Only the collaborators owned by *other* mixins are stubbed; everything in
    ``LibraryPageMixin`` / ``AppCrudMixin`` runs for real.
    """

    def __init__(self, apps: list[AppInfo]) -> None:
        from PySide6.QtWidgets import QLabel

        super().__init__()
        self.apps = list(apps)
        self.cfg = None
        self._view_mode = "grid"
        self._active_category = ""
        self._pod_state = "running"
        self.pages = None
        self.info_label = QLabel()
        self._refresh_state = "idle"
        self._refresh_thread = None
        self._refresh_worker = None
        self._discovery_automatic = False
        self._refresh_was_automatic = False
        self._auto_discovery_attempts = 0
        self._auto_discovery_generation = 0
        self._first_install_pending = False
        self._first_install_setup_succeeded = False
        self.launched: list[str] = []
        self.edited: list[str] = []
        self.deleted: list[str] = []
        self.reset_calls: list[str] = []
        self.hidden_toggles: list[str] = []
        self.added = 0
        self.started_pod = 0
        self.switched: list[int] = []
        self.suspends = 0
        self.resumes = 0
        self.desktops = 0

    # --- collaborators owned by sibling mixins -------------------------
    def _launch_app(self, app: AppInfo) -> None:
        self.launched.append(app.name)

    def _on_add_app(self) -> None:
        self.added += 1

    def _on_start_pod(self) -> None:
        self.started_pod += 1

    def _switch_page(self, index: int) -> None:
        self.switched.append(index)

    def _on_suspend(self) -> None:
        self.suspends += 1

    def _on_resume(self) -> None:
        self.resumes += 1

    def _on_open_desktop(self) -> None:
        self.desktops += 1


class _CrudHarness(_PageHarness):
    """``_PageHarness`` with the CRUD entry points left REAL (AppCrudMixin)."""

    def _on_add_app(self) -> None:
        AppCrudMixin._on_add_app(self)


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch):
    """A built library page with every outward call stubbed."""
    _ensure_qapp()
    import winpodx.gui._main_window_library as lib

    monkeypatch.setattr(lib, "list_active_sessions", lambda: [])
    monkeypatch.setattr(lib, "kill_session", lambda name: True)

    def _make(apps: list[AppInfo], cls=_PageHarness):
        host = cls(apps)
        host._page = host._build_library_page()
        return host

    return _make


def _tile_count(host) -> int:
    """Widgets in the app-list layout minus the trailing stretch spacer."""
    layout = host.app_list_layout
    return sum(1 for i in range(layout.count()) if layout.itemAt(i).widget() is not None)


def test_build_library_page_wires_the_toolbar_and_populates_the_grid(page) -> None:
    host = page([_app("word", "Microsoft Word"), _app("calc", "Calculator")])

    assert host.search_box.text() == ""
    assert host.btn_grid.isChecked() is True
    assert host.btn_list.isChecked() is False
    assert _shown(host.btn_deleted) is False  # no tombstones
    assert _shown(host.refresh_progress) is False
    # Grid view packs every tile into ONE grid widget.
    assert _tile_count(host) == 1


def test_list_view_emits_one_tile_widget_per_app(page) -> None:
    host = page([_app("word"), _app("calc"), _app("paint")])

    host._set_view("list")

    assert host._view_mode == "list"
    assert host.btn_list.isChecked() is True
    assert host.btn_grid.isChecked() is False
    assert _tile_count(host) == 3


def test_typing_in_the_search_box_drives_the_rebuild(page) -> None:
    host = page([_app("word", "Microsoft Word"), _app("calc", "Calculator")])
    host._set_view("list")

    host.search_box.setText("calc")  # textChanged -> _filter_apps

    assert _tile_count(host) == 1


def test_category_chips_are_built_from_the_app_categories(page) -> None:
    host = page(
        [
            _app("word", categories=["Office"]),
            _app("gimp", categories=["Graphics"]),
            _app("vlc", categories=["Graphics", "Video"]),
        ]
    )
    labels = [b.text() for b in host._category_btns]
    assert labels[0] == "All 3"
    assert set(labels[1:]) == {"Graphics 2", "Office 1", "Video 1"}
    assert host._category_more_btn is None
    assert host._overflow_categories == []


def test_all_chip_and_search_prompt_use_ui_language(page, monkeypatch) -> None:
    from winpodx.core import i18n

    monkeypatch.setattr(i18n, "_catalog", i18n._load_catalog("ko"))
    host = page([_app("word", categories=["Office"])])
    all_chip, office_chip = host._category_btns

    assert host.search_box.placeholderText() == "이름으로 앱 검색…"
    assert all_chip.text() == "전체 1"

    office_chip.click()
    all_chip.click()
    host._sync_category_chip_counts()
    assert host._active_category == ""
    assert all_chip.isChecked()
    assert all_chip.text() == "전체 1"


def test_category_chips_collapse_the_overflow_into_a_more_menu(page) -> None:
    apps = [_app(f"a{i}", categories=[f"Cat{i:02d}"]) for i in range(11)]
    host = page(apps)

    # "All" + 8 inline chips + the overflow chip.
    assert len(host._category_btns) == 10
    assert host._category_more_btn is not None
    assert host._overflow_categories == ["Cat08", "Cat09", "Cat10"]
    # Nothing is silently dropped: every overflow category has a menu action.
    actions = [a.text() for a in host._category_more_btn.menu().actions()]
    assert actions == ["Cat08", "Cat09", "Cat10"]


def test_overflow_menu_action_applies_the_category_filter(page) -> None:
    apps = [_app(f"a{i}", categories=[f"Cat{i:02d}"]) for i in range(11)]
    host = page(apps)
    host._set_view("list")

    [action] = [a for a in host._category_more_btn.menu().actions() if a.text() == "Cat09"]
    action.trigger()

    assert host._active_category == "Cat09"
    assert _tile_count(host) == 1


def test_empty_state_when_a_search_matches_nothing(page, monkeypatch) -> None:
    import winpodx.gui._main_window_library as lib

    captured: list[tuple] = []
    real = lib.make_empty_panel

    def _spy(title, body="", **kw):
        captured.append((title, body, kw))
        return real(title, body, **kw)

    monkeypatch.setattr(lib, "make_empty_panel", _spy)

    host = page([_app("word", "Microsoft Word")])
    captured.clear()
    host.search_box.setText("zzz-no-match")

    assert _tile_count(host) == 1  # exactly the empty panel
    title, _body, kw = captured[-1]
    assert "zzz-no-match" in title  # the query is echoed back
    assert kw.get("action_cb") is None  # no Start-Windows affordance


def test_empty_state_offers_start_windows_when_the_pod_is_down(page) -> None:
    host = page([])
    host._pod_state = "stopped"

    panel = host._make_empty_state()

    from PySide6.QtWidgets import QPushButton

    buttons = panel.findChildren(QPushButton)
    assert len(buttons) == 1
    buttons[0].click()
    assert host.started_pod == 1


def test_empty_state_has_no_start_button_while_windows_is_installing(page) -> None:
    from PySide6.QtWidgets import QPushButton

    from winpodx.core.config import Config

    host = page([])
    host.cfg = Config()
    host.cfg.pod.initialized = False
    host._pod_state = "starting"

    panel = host._make_empty_state()

    assert panel.findChildren(QPushButton) == []
    assert host.started_pod == 0


def test_empty_state_when_everything_is_hidden(page, monkeypatch) -> None:
    import winpodx.gui._main_window_library as lib

    captured: list[str] = []
    real = lib.make_empty_panel
    monkeypatch.setattr(
        lib,
        "make_empty_panel",
        lambda title, body="", **kw: (captured.append(title), real(title, body, **kw))[1],
    )

    host = page([_app("shim", hidden=True)])
    captured.clear()
    host._make_empty_state()

    all_hidden_title = captured[-1]
    # Distinct from the "no apps yet" copy: hiding is the cause, not emptiness.
    host2 = page([])
    captured.clear()
    host2._make_empty_state()
    assert all_hidden_title != captured[-1]


def test_hidden_toggle_button_round_trips_through_the_real_widget(page) -> None:
    host = page([_app("word"), _app("shim", hidden=True)])
    host._set_view("list")
    assert _tile_count(host) == 1
    assert _shown(host.btn_show_hidden) is True

    host.btn_show_hidden.click()  # checkable -> toggles then fires the handler

    assert host._show_hidden is True
    assert _tile_count(host) == 2


def test_running_strip_renders_one_chip_per_live_session(page, monkeypatch) -> None:
    import winpodx.gui._main_window_library as lib
    from winpodx.core.process import TrackedProcess

    monkeypatch.setattr(
        lib,
        "list_active_sessions",
        lambda: [TrackedProcess(app_name="word", pid=1), TrackedProcess(app_name="calc", pid=2)],
    )
    host = page([_app("word", "Microsoft Word")])
    host._refresh_running_strip()

    assert _shown(host._running_section) is True
    chips = [
        host._running_row.itemAt(i).widget()
        for i in range(host._running_row.count())
        if host._running_row.itemAt(i).widget() is not None
    ]
    assert len(chips) == 2


def test_running_strip_survives_an_enumeration_failure(page, monkeypatch) -> None:
    import winpodx.gui._main_window_library as lib

    def _boom():
        raise OSError("runtime dir vanished")

    monkeypatch.setattr(lib, "list_active_sessions", _boom)
    host = page([_app("word")])

    host._refresh_running_strip()  # must not raise

    assert host._running_row.count() == 0


def test_terminate_session_kills_by_name_then_rebuilds_the_strip(page, monkeypatch) -> None:
    import winpodx.gui._main_window_library as lib

    killed: list[str] = []
    monkeypatch.setattr(lib, "kill_session", lambda name: killed.append(name) or True)
    host = page([_app("word")])

    host._terminate_session("word")

    assert killed == ["word"]


def test_terminate_session_ignores_a_kill_failure(page, monkeypatch) -> None:
    import winpodx.gui._main_window_library as lib

    def _boom(_name):
        raise RuntimeError("no such session")

    monkeypatch.setattr(lib, "kill_session", _boom)
    host = page([_app("word")])

    host._terminate_session("word")  # best-effort: must not propagate


def test_command_bar_surfaces_matching_quick_actions(page) -> None:
    host = page([_app("word")])
    label, _icon, _handler = host._command_specs()[0]

    host._refresh_commands(label.lower())

    assert _shown(host._commands_section) is True
    assert host._commands_layout.count() >= 1


def test_command_bar_stays_empty_for_a_blank_query(page) -> None:
    host = page([_app("word")])
    host._refresh_commands("")
    assert host._commands_layout.count() == 0
    assert _shown(host._commands_section) is False


def test_command_bar_caps_the_result_list_at_five(page) -> None:
    host = page([_app("word")])
    # Every spec label contains at least one of these; use the empty-ish match
    # by feeding a substring shared by all labels is not possible, so drive the
    # cap through a stubbed spec list instead.
    host._command_specs = lambda: [(f"zzcmd{i}", "gear", lambda: None) for i in range(9)]

    host._refresh_commands("zzcmd")

    assert host._commands_layout.count() == 5


def test_command_row_click_invokes_the_handler(page) -> None:
    host = page([_app("word")])
    fired: list[int] = []
    host._command_specs = lambda: [("zzjump", "gear", lambda: fired.append(1))]
    host._refresh_commands("zzjump")

    row = host._commands_layout.itemAt(0).widget()
    # _make_command_row replaces mousePressEvent with `lambda _e, fn=...: fn()`.
    row.mousePressEvent(None)
    assert fired == [1]


def test_select_mode_forces_list_view_and_reveals_the_batch_bar(page) -> None:
    host = page([_app("word"), _app("calc")])
    assert _shown(host._batch_bar) is False

    host.btn_select.click()

    assert host._select_mode is True
    assert host._view_mode == "list"  # grid can't host a checkbox
    assert host.btn_grid.isEnabled() is False
    assert _shown(host._batch_bar) is True
    assert host._batch_remove_btn.isEnabled() is False  # nothing selected yet


def test_tile_checkboxes_drive_the_batch_selection(page) -> None:
    from PySide6.QtWidgets import QCheckBox

    host = page([_app("word"), _app("calc")])
    host.btn_select.click()

    boxes = []
    for i in range(host.app_list_layout.count()):
        w = host.app_list_layout.itemAt(i).widget()
        if w is not None:
            boxes.extend(w.findChildren(QCheckBox))
    assert len(boxes) == 2

    boxes[0].setChecked(True)
    assert host._selected_names == {"word"}
    assert host._batch_remove_btn.isEnabled() is True
    assert host._batch_hide_btn.isEnabled() is True
    assert "1" in host._batch_label.text()

    boxes[0].setChecked(False)
    assert host._selected_names == set()
    assert host._batch_remove_btn.isEnabled() is False


def test_select_all_checks_only_displayed_search_and_category_rows(page) -> None:
    from PySide6.QtWidgets import QCheckBox

    host = page(
        [
            _app("word", "Microsoft Word", categories=["Office"]),
            _app("excel", "Microsoft Excel", categories=["Office"]),
            _app("paint", "Microsoft Paint", categories=["Graphics"]),
            _app("shim", "Microsoft Shim", categories=["Office"], hidden=True),
        ]
    )
    host.search_box.setText("Microsoft")
    host._set_category("Office")
    host.btn_select.click()

    host._batch_select_all_btn.click()

    assert host._selected_names == {"word", "excel"}
    assert [
        host.app_list_layout.itemAt(i).widget().findChild(QCheckBox).isChecked() for i in range(2)
    ] == [True, True]
    assert "2" in host._batch_label.text()
    assert host._batch_hide_btn.isEnabled()
    host._batch_select_all_btn.click()
    assert host._selected_names == {"word", "excel"}


def test_select_all_includes_hidden_rows_only_when_displayed(page) -> None:
    host = page([_app("word"), _app("shim", hidden=True)])
    host.btn_show_hidden.click()
    host.btn_select.click()

    host._batch_select_all_btn.click()

    assert host._selected_names == {"word", "shim"}


def test_filter_changes_prune_stale_selection_and_disable_empty_select_all(page) -> None:
    host = page(
        [
            _app("word", categories=["Office"]),
            _app("excel", categories=["Office"]),
            _app("paint", categories=["Graphics"]),
        ]
    )
    host.btn_select.click()
    host._batch_select_all_btn.click()

    host.search_box.setText("word")
    assert host._selected_names == {"word"}
    assert "1" in host._batch_label.text()

    host._set_category("Graphics")
    assert host._selected_names == set()
    assert host._batch_hide_btn.isEnabled() is False
    assert host._batch_select_all_btn.isEnabled() is False

    host.search_box.clear()
    assert host._batch_select_all_btn.isEnabled() is True
    assert host._selected_names == set()


def test_hidden_toggle_and_reload_prune_selection_that_is_no_longer_displayed(page) -> None:
    host = page([_app("word"), _app("shim", hidden=True)])
    host.btn_show_hidden.click()
    host.btn_select.click()
    host._batch_select_all_btn.click()

    host.btn_show_hidden.click()
    assert host._selected_names == {"word"}

    host.apps = []
    host._filter_apps("")
    assert host._selected_names == set()
    assert host._batch_hide_btn.isEnabled() is False
    assert host._batch_select_all_btn.isEnabled() is False


def test_row_and_label_clicks_toggle_checkbox_without_launching(page) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QCheckBox, QLabel

    host = page([_app("word", "Microsoft Word")])
    host.btn_select.click()
    host._page.show()
    _ensure_qapp().processEvents()
    tile = host.app_list_layout.itemAt(0).widget()
    box = tile.findChild(QCheckBox)
    labels = tile.findChildren(QLabel)

    for target, selected in (
        (tile, True),
        (labels[0], False),
        (labels[-2], True),
        (labels[-1], False),
    ):
        QTest.mouseClick(target, Qt.MouseButton.LeftButton)
        assert box.isChecked() is selected
        assert host._selected_names == ({"word"} if selected else set())
    QTest.mouseClick(box, Qt.MouseButton.LeftButton)
    assert box.isChecked() is True
    assert host._selected_names == {"word"}
    assert host.launched == []


def test_row_click_preserves_child_actions_and_non_selection_behavior(page) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QCheckBox, QPushButton

    host = page([_app("word")])
    host._on_edit_app = lambda app: host.edited.append(app.name)
    host._on_toggle_app_hidden = lambda app: host.hidden_toggles.append(app.name)
    host._on_delete_app = lambda app: host.deleted.append(app.name)
    host._set_view("list")
    host._page.show()
    _ensure_qapp().processEvents()
    tile = host.app_list_layout.itemAt(0).widget()
    QTest.mouseClick(tile, Qt.MouseButton.LeftButton)
    assert host.launched == []
    assert host._selected_names == set()

    host.btn_select.click()
    _ensure_qapp().processEvents()
    tile = host.app_list_layout.itemAt(0).widget()
    box = tile.findChild(QCheckBox)
    QTest.mouseClick(tile, Qt.MouseButton.RightButton)
    assert box.isChecked() is False
    for button in tile.findChildren(QPushButton):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert box.isChecked() is False
    assert host.launched == ["word"]
    assert host.edited == ["word"]
    assert host.hidden_toggles == ["word"]
    assert host.deleted == ["word"]


def test_hide_selected_ignores_stale_and_unselected_visible_names(page, monkeypatch) -> None:
    import winpodx.core.app as app_mod

    hidden: list[str] = []
    monkeypatch.setattr(
        app_mod,
        "set_app_hidden",
        lambda name, value: hidden.append(name) or _app(name, hidden=value),
    )
    host = page([_app("word"), _app("excel"), _app("paint")])
    host._reload_apps = lambda: None
    host.btn_select.click()
    host.search_box.setText("word")
    host._on_tile_checked("word", True)
    host._selected_names.add("paint")

    host._batch_hide_btn.click()

    assert hidden == ["word"]
    assert host._selected_names == set()
    assert host._select_mode is False
    assert host.info_label.text().endswith("1 apps")


def test_exit_select_mode_clears_the_selection_and_reenables_grid(page) -> None:
    host = page([_app("word")])
    host.btn_select.click()
    host._on_tile_checked("word", True)

    host._exit_select_mode()

    assert host._select_mode is False
    assert host._selected_names == set()
    assert host.btn_grid.isEnabled() is True
    assert _shown(host._batch_bar) is False


def test_batch_actions_are_noops_with_an_empty_selection(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    asked: list[int] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *a, **k: asked.append(1) or QMessageBox.StandardButton.Yes),
    )
    host = page([_app("word")])
    host._selected_names = set()

    host._on_batch_remove()
    host._on_batch_hide()

    assert asked == []  # never even prompted


def test_deleted_button_appears_only_when_tombstones_exist(page) -> None:
    from winpodx.core.app import suppress_app_slug

    host = page([_app("word")])
    host._refresh_deleted_button()
    assert _shown(host.btn_deleted) is False

    suppress_app_slug("paint")
    suppress_app_slug("notepad")
    host._refresh_deleted_button()

    assert _shown(host.btn_deleted) is True
    assert "2" in host.btn_deleted.text()


def test_open_deleted_apps_is_a_noop_without_tombstones(page, monkeypatch) -> None:
    import winpodx.gui.deleted_apps_dialog as dlg_mod

    opened: list[int] = []
    monkeypatch.setattr(
        dlg_mod, "DeletedAppsDialog", lambda *a, **k: opened.append(1) or _NeverDialog()
    )
    host = page([_app("word")])

    host._on_open_deleted_apps()

    assert opened == []


class _NeverDialog:
    def exec(self) -> int:  # pragma: no cover - the test asserts it is unused
        raise AssertionError("dialog should not have been constructed")


def test_open_deleted_apps_passes_sorted_slugs_and_wires_restore(page, monkeypatch) -> None:
    import winpodx.gui.deleted_apps_dialog as dlg_mod
    from winpodx.core.app import suppress_app_slug, suppressed_app_slugs

    for slug in ("paint", "notepad", "wordpad"):
        suppress_app_slug(slug)

    seen: dict = {}

    class _FakeDialog:
        def __init__(self, parent, *, slugs, on_restore) -> None:
            seen["slugs"] = list(slugs)
            self._on_restore = on_restore

        def exec(self) -> int:
            self._on_restore(["notepad"])  # user restores exactly one
            return 1

    monkeypatch.setattr(dlg_mod, "DeletedAppsDialog", _FakeDialog)
    host = page([_app("word")])
    host._on_refresh_apps = lambda: None

    host._on_open_deleted_apps()

    assert seen["slugs"] == ["notepad", "paint", "wordpad"]  # sorted
    assert suppressed_app_slugs() == {"paint", "wordpad"}
    assert "2" in host.btn_deleted.text()  # button re-counted after the dialog


def test_app_context_menu_offers_reset_only_with_a_discovered_twin(page, monkeypatch) -> None:
    from PySide6.QtCore import QPoint

    import winpodx.gui._main_window_library as lib
    from winpodx.utils.paths import data_dir

    built: list[_FakeMenu] = []
    monkeypatch.setattr(lib, "QMenu", lambda _parent: _FakeMenu(built))

    host = page([_app("word", source="user")])

    host._show_app_menu(host.apps[0], QPoint(0, 0))
    labels_no_twin = [a.text() for a in built[-1].actions()]

    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text('name = "word"\n', encoding="utf-8")
    host._show_app_menu(host.apps[0], QPoint(0, 0))
    labels_with_twin = [a.text() for a in built[-1].actions()]

    assert len(labels_with_twin) == len(labels_no_twin) + 1
    extra = set(labels_with_twin) - set(labels_no_twin)
    assert len(extra) == 1


def test_app_context_menu_actions_route_to_the_crud_handlers(page, monkeypatch) -> None:
    from PySide6.QtCore import QPoint

    import winpodx.gui._main_window_library as lib

    built: list[_FakeMenu] = []
    monkeypatch.setattr(lib, "QMenu", lambda _parent: _FakeMenu(built))

    host = page([_app("word")])
    host._on_edit_app = lambda a: host.edited.append(a.name)
    host._on_delete_app = lambda a: host.deleted.append(a.name)
    host._on_toggle_app_hidden = lambda a: host.hidden_toggles.append(a.name)

    host._show_app_menu(host.apps[0], QPoint(0, 0))
    actions = built[-1].actions()
    assert [a.text() for a in actions[:4]] == ["Launch", "Pin", "Edit", "Hide"]
    actions[2].trigger()
    actions[3].trigger()
    actions[4].trigger()

    assert host.edited == ["word"]
    assert host.hidden_toggles == ["word"]
    assert host.deleted == ["word"]


class _FakeAction:
    def __init__(self, text: str) -> None:
        self._text = text
        self._callback = lambda: None
        self.triggered = self

    def text(self) -> str:
        return self._text

    def setIcon(self, _icon) -> None:  # noqa: N802 - Qt signature
        pass

    def connect(self, callback) -> None:
        self._callback = callback

    def trigger(self) -> None:
        self._callback()


class _FakeMenu:
    def __init__(self, sink: list) -> None:
        self._actions: list[_FakeAction] = []
        self._sink = sink

    def setStyleSheet(self, _ss: str) -> None:  # noqa: N802 - Qt signature
        pass

    def addAction(self, text: str) -> _FakeAction:  # noqa: N802 - Qt signature
        action = _FakeAction(text)
        self._actions.append(action)
        return action

    def actions(self) -> list[_FakeAction]:
        return self._actions

    def exec(self, _global_pos) -> None:
        self._sink.append(self)


def test_toggle_pin_app_round_trips_launcher_state(page, monkeypatch) -> None:
    from winpodx.gui import launcher_state

    host = page([_app("word", "Microsoft Word")])

    host._on_toggle_pin_app(host.apps[0])
    assert launcher_state.get_pinned() == ["word"]

    host._on_toggle_pin_app(host.apps[0])
    assert launcher_state.get_pinned() == []


def test_pinned_row_shows_pinned_apps_and_hides_when_empty(page) -> None:
    from winpodx.gui import launcher_state

    host = page([_app("word", "Microsoft Word"), _app("calc", "Calculator")])
    assert _shown(host._pinned_section) is False

    launcher_state.pin("word")
    host._refresh_launcher_home()

    assert _shown(host._pinned_section) is True
    widgets = [
        host._pinned_row.itemAt(i).widget()
        for i in range(host._pinned_row.count())
        if host._pinned_row.itemAt(i).widget() is not None
    ]
    assert len(widgets) == 1


def _press(button):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    return QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(1, 1),
        QPointF(1, 1),
        button,
        button,
        Qt.KeyboardModifier.NoModifier,
    )


def test_app_tile_left_click_launches_the_app(page) -> None:
    from PySide6.QtCore import Qt

    host = page([_app("word", "Microsoft Word")])
    tile = host._make_app_card(host.apps[0])

    tile.mousePressEvent(_press(Qt.MouseButton.LeftButton))
    assert host.launched == ["word"]

    tile.mousePressEvent(_press(Qt.MouseButton.RightButton))
    assert host.launched == ["word"]  # right-click must NOT launch


def test_list_tile_buttons_launch_edit_hide_and_delete(page) -> None:
    from PySide6.QtWidgets import QPushButton

    host = page([_app("word", "Microsoft Word")])
    host._on_edit_app = lambda a: host.edited.append(a.name)
    host._on_delete_app = lambda a: host.deleted.append(a.name)
    host._on_toggle_app_hidden = lambda a: host.hidden_toggles.append(a.name)

    tile = host._make_app_tile(host.apps[0])
    buttons = tile.findChildren(QPushButton)
    # Launch, Edit, Hide, Delete -- no Reset without a discovered twin.
    assert len(buttons) == 4
    for btn in buttons:
        btn.click()

    assert host.launched == ["word"]
    assert host.edited == ["word"]
    assert host.hidden_toggles == ["word"]
    assert host.deleted == ["word"]


def test_list_tile_grows_a_reset_button_with_a_discovered_twin(page) -> None:
    from PySide6.QtWidgets import QPushButton

    from winpodx.utils.paths import data_dir

    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text('name = "word"\n', encoding="utf-8")

    host = page([_app("word", "Microsoft Word", source="user")])
    host._on_reset_app = lambda a: host.reset_calls.append(a.name)

    tile = host._make_app_tile(host.apps[0])
    buttons = tile.findChildren(QPushButton)
    assert len(buttons) == 5  # Launch, Edit, Reset, Hide, Delete

    buttons[2].click()
    assert host.reset_calls == ["word"]


def test_focus_session_prefers_wmctrl_then_xdotool(page, monkeypatch) -> None:
    import shutil
    import subprocess

    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: calls.append(list(cmd)))
    host = page([_app("word")])

    monkeypatch.setattr(shutil, "which", lambda tool: "/usr/bin/wmctrl" if tool == "wmctrl" else "")
    host._focus_session("word")
    assert calls[-1][0] == "wmctrl"

    monkeypatch.setattr(
        shutil, "which", lambda tool: "/usr/bin/xdotool" if tool == "xdotool" else ""
    )
    host._focus_session("word")
    assert calls[-1][0] == "xdotool"

    monkeypatch.setattr(shutil, "which", lambda tool: None)
    before = len(calls)
    host._focus_session("word")
    assert len(calls) == before  # neither tool present -> no subprocess at all


def test_focus_session_swallows_a_subprocess_failure(page, monkeypatch) -> None:
    import shutil
    import subprocess

    monkeypatch.setattr(shutil, "which", lambda tool: "/usr/bin/wmctrl")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("nope")))
    host = page([_app("word")])

    host._focus_session("word")  # best-effort: must never break the UI


def test_reset_app_decline_has_no_effect(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    import winpodx.core.app as app_mod

    calls: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
    )
    monkeypatch.setattr(app_mod, "reset_app_profile", lambda name: calls.append(name))
    host = page([_app("word")], cls=_CrudHarness)

    host._on_reset_app(host.apps[0])

    assert calls == []


def test_reset_app_reports_missing_detected_profile(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    import winpodx.core.app as app_mod

    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )
    monkeypatch.setattr(app_mod, "reset_app_profile", lambda _name: None)
    host = page([_app("word", "Microsoft Word")], cls=_CrudHarness)

    host._on_reset_app(host.apps[0])

    assert "Microsoft Word" in host.info_label.text()


def test_reset_app_reloads_after_success(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    import winpodx.core.app as app_mod

    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )
    monkeypatch.setattr(app_mod, "reset_app_profile", lambda _name: _app("word", "Detected Word"))
    host = page([_app("word")], cls=_CrudHarness)
    reloads: list[int] = []
    host._reload_apps = lambda: reloads.append(1)

    host._on_reset_app(host.apps[0])

    assert reloads == [1]
    assert "Detected Word" in host.info_label.text()


def test_delete_discovered_app_stubs_every_outward_effect(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    import winpodx.core.app as app_mod
    import winpodx.desktop.entry as entry_mod
    import winpodx.gui.app_dialog as dialog_mod

    deleted: list[str] = []
    desktop_removed: list[str] = []
    suppressed: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )
    monkeypatch.setattr(dialog_mod, "delete_app_profile", lambda name: deleted.append(name))
    monkeypatch.setattr(
        entry_mod, "remove_desktop_entry", lambda name: desktop_removed.append(name)
    )
    monkeypatch.setattr(app_mod, "suppress_app_slug", lambda name: suppressed.append(name))
    host = page([_app("word", source="discovered")], cls=_CrudHarness)
    host._reload_apps = lambda: None

    host._on_delete_app(host.apps[0])

    assert deleted == ["word"]
    assert desktop_removed == ["word"]
    assert suppressed == ["word"]


def test_toggle_hidden_passes_inverse_state_and_reloads(page, monkeypatch) -> None:
    import winpodx.core.app as app_mod

    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        app_mod,
        "set_app_hidden",
        lambda name, hidden: calls.append((name, hidden)) or _app(name, hidden=hidden),
    )
    host = page([_app("word")], cls=_CrudHarness)
    reloads: list[int] = []
    host._reload_apps = lambda: reloads.append(1)

    host._on_toggle_app_hidden(host.apps[0])

    assert calls == [("word", True)]
    assert reloads == [1]
    assert "word" in host.info_label.text().lower()


class _FakeDialogResult:
    def __init__(self, *_args, **_kwargs) -> None:
        self.data = {
            "name": "word",
            "full_name": "Microsoft Word",
            "executable": "C:\\Word\\word.exe",
            "categories": ["Office"],
            "mime_types": [],
        }

    def exec(self) -> int:
        return 1

    def get_result(self):
        return self.data

    def chosen_icon_path(self) -> str:
        return "/picked/icon.svg"


def test_add_app_saves_profile_and_custom_icon(page, monkeypatch) -> None:
    import winpodx.gui.app_dialog as dialog_mod

    saved: list[dict] = []
    icons: list[tuple[str, str]] = []
    monkeypatch.setattr(dialog_mod, "AppProfileDialog", _FakeDialogResult)
    monkeypatch.setattr(dialog_mod, "save_app_profile", lambda data: saved.append(data))
    monkeypatch.setattr(
        dialog_mod, "set_custom_icon", lambda path, name: icons.append((path, name))
    )
    host = page([], cls=_CrudHarness)
    reloads: list[int] = []
    host._reload_apps = lambda: reloads.append(1)

    host._on_add_app()

    assert saved[0]["name"] == "word"
    assert icons == [("/picked/icon.svg", "word")]
    assert reloads == [1]


def test_edit_app_saves_profile_and_custom_icon(page, monkeypatch) -> None:
    import winpodx.gui.app_dialog as dialog_mod

    saved: list[dict] = []
    icons: list[tuple[str, str]] = []
    preserved: list[tuple[str, str]] = []
    monkeypatch.setattr(dialog_mod, "AppProfileDialog", _FakeDialogResult)
    monkeypatch.setattr(dialog_mod, "save_app_profile", lambda data: saved.append(data))
    monkeypatch.setattr(
        dialog_mod, "set_custom_icon", lambda path, name: icons.append((path, name))
    )
    monkeypatch.setattr(
        dialog_mod, "preserve_app_icon", lambda path, name: preserved.append((path, name))
    )
    host = page([_app("word")], cls=_CrudHarness)
    host._reload_apps = lambda: None

    host._on_edit_app(host.apps[0])

    assert saved[0]["name"] == "word"
    assert icons == [("/picked/icon.svg", "word")]
    assert preserved == []


class _FakeSignal:
    def __init__(self) -> None:
        self.callbacks: list = []

    def connect(self, callback) -> None:
        self.callbacks.append(callback)


class _FakeThread:
    def __init__(self, _parent) -> None:
        self.started = _FakeSignal()
        self.finished = _FakeSignal()
        self.started_count = 0
        self.waited = 0

    def start(self) -> None:
        self.started_count += 1

    def quit(self) -> None:
        pass

    def deleteLater(self) -> None:  # noqa: N802 - Qt signature
        pass

    def wait(self) -> None:
        self.waited += 1


class _FakeWorker:
    def __init__(self, *, require_agent: bool = False) -> None:
        self.require_agent = require_agent
        self.succeeded = _FakeSignal()
        self.failed = _FakeSignal()
        self.finished = _FakeSignal()
        self.thread = None

    def moveToThread(self, thread) -> None:  # noqa: N802 - Qt signature
        self.thread = thread

    def run(self) -> None:
        pass


def test_refresh_apps_wires_worker_and_keeps_both_references(page, monkeypatch) -> None:
    import winpodx.gui._main_window_apps as apps_mod

    monkeypatch.setattr(apps_mod, "QThread", _FakeThread)
    monkeypatch.setattr(apps_mod, "DiscoveryWorker", _FakeWorker)
    host = page([_app("word")], cls=_CrudHarness)

    host._on_refresh_apps()

    assert host._refresh_state == "scanning"
    assert host._refresh_worker.thread is host._refresh_thread
    assert host._refresh_thread.started_count == 1
    assert host.refresh_btn.isEnabled() is False


@pytest.mark.parametrize(
    ("pending", "automatic", "strict"),
    [(False, False, False), (False, True, True), (True, False, True)],
)
def test_first_install_refresh_carries_strict_origin_to_worker(
    retry_scan, pending, automatic, strict
) -> None:
    # Given a manual or automatic request on a fresh or established window.
    host, _queued, _failures = retry_scan
    host._first_install_pending = pending
    # When the real refresh entry point builds its worker.
    host._on_refresh_apps(automatic=automatic)
    # Then policy is explicit on the worker, independent of the GUI-thread context.
    assert host._refresh_worker.require_agent is strict
    assert host._refresh_was_automatic is automatic


def test_first_install_blocks_direct_automatic_refresh(retry_scan) -> None:
    # Given a still-pending first install.
    host, _queued, _failures = retry_scan
    host._first_install_pending = True
    # When an automatic request arrives without a timer.
    host._on_refresh_apps(automatic=True)
    # Then no thread or worker is created.
    assert host._refresh_thread is None
    assert host._refresh_state == "idle"


def test_first_install_blocks_auto_discovery_scheduling(retry_scan) -> None:
    # Given a still-pending first install.
    host, queued, _failures = retry_scan
    host._first_install_pending = True
    # When the automatic discovery scheduler is called.
    host._queue_auto_discovery(2000)
    # Then no callback is armed.
    assert queued == []
    assert host._discovery_automatic is False


def test_first_install_blocks_already_queued_discovery(retry_scan) -> None:
    # Given a callback queued before protection became pending.
    host, queued, _failures = retry_scan
    host._queue_auto_discovery(2000)
    callback = queued.pop()[1]
    host._first_install_pending = True
    # When the queued callback arrives.
    callback()
    # Then it consumes its origin without starting a guest scan.
    assert host._refresh_thread is None
    assert host._discovery_automatic is False


def test_auto_discovery_does_not_duplicate_an_existing_timer(retry_scan) -> None:
    # Given an already queued retry and its generation.
    host, queued, _failures = retry_scan
    host._queue_auto_discovery(60_000)
    generation = host._auto_discovery_generation
    # When health-ready also asks for discovery.
    host._queue_auto_discovery(2000)
    # Then the bounded retry retains its delay and generation.
    assert len(queued) == 1
    assert queued[0][0] == 60_000
    assert host._auto_discovery_generation == generation


def test_refresh_apps_ignores_reclick_while_thread_reference_is_live(page, monkeypatch) -> None:
    import winpodx.gui._main_window_apps as apps_mod

    created: list[_FakeThread] = []
    monkeypatch.setattr(
        apps_mod, "QThread", lambda parent: created.append(_FakeThread(parent)) or created[-1]
    )
    monkeypatch.setattr(apps_mod, "DiscoveryWorker", _FakeWorker)
    host = page([_app("word")], cls=_CrudHarness)

    host._on_refresh_apps()
    host._set_refresh_state("idle")
    host._on_refresh_apps()

    assert len(created) == 1


def test_cleanup_refresh_worker_waits_before_dropping_references(page) -> None:
    host = page([_app("word")], cls=_CrudHarness)
    thread = _FakeThread(host)
    host._refresh_thread = thread
    host._refresh_worker = _FakeWorker()

    host._cleanup_refresh_worker()

    assert thread.waited == 1
    assert host._refresh_thread is None
    assert host._refresh_worker is None


def test_refresh_success_reloads_and_reports_count(page, monkeypatch) -> None:
    import winpodx.gui._main_window_apps as apps_mod

    toasts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        apps_mod, "show_toast", lambda _host, msg, *, kind: toasts.append((msg, kind))
    )
    host = page([_app("word")], cls=_CrudHarness)
    reloads: list[int] = []
    host._reload_apps = lambda: reloads.append(1)

    host._on_refresh_succeeded(3)

    assert reloads == [1]
    assert toasts[0][1] == "success"
    assert "3" in host.info_label.text()


def test_automatic_discovery_retries_while_windows_is_still_starting(page, monkeypatch) -> None:
    import winpodx.gui._main_window_apps as apps_mod

    queued: list[tuple[int, Callable[[], None]]] = []
    monkeypatch.setattr(apps_mod, "QThread", _FakeThread)
    monkeypatch.setattr(apps_mod, "DiscoveryWorker", _FakeWorker)
    monkeypatch.setattr(
        apps_mod.QTimer, "singleShot", lambda delay, callback: queued.append((delay, callback))
    )
    host = page([], cls=_CrudHarness)
    host._pod_state = "running"
    host._refresh_was_automatic = True
    host._auto_discovery_attempts = 0

    host._on_refresh_failed("timeout", "ERRCONNECT_ACTIVATION_TIMEOUT")

    assert host._refresh_state == "idle"
    assert len(queued) == 1
    delay, callback = queued[0]
    assert delay == 60_000
    assert host._discovery_automatic is True
    assert "retry" in host.info_label.text().lower()
    callback()
    assert host._refresh_thread.started_count == 1
    assert host._refresh_was_automatic is True
    assert host._discovery_automatic is False


def test_automatic_discovery_shows_dialog_after_retry_budget(page, monkeypatch) -> None:
    import winpodx.gui._main_window_apps as apps_mod

    queued: list[tuple[int, object]] = []
    monkeypatch.setattr(
        apps_mod.QTimer, "singleShot", lambda delay, callback: queued.append((delay, callback))
    )
    host = page([], cls=_CrudHarness)
    host._pod_state = "running"
    host._refresh_was_automatic = True
    host._auto_discovery_attempts = len(apps_mod._AUTO_DISCOVERY_RETRY_DELAYS_MS)

    host._on_refresh_failed("timeout", "still installing")

    assert queued and queued[0][0] == 0
    assert host.info_label.text() == "App discovery failed"


def test_refresh_failure_defers_dialog_to_timer(page, monkeypatch) -> None:
    import winpodx.gui._main_window_apps as apps_mod

    queued: list = []
    monkeypatch.setattr(
        apps_mod.QTimer, "singleShot", lambda _delay, callback: queued.append(callback)
    )
    host = page([_app("word")], cls=_CrudHarness)

    host._on_refresh_failed("timeout", "slow guest")

    assert host._refresh_state == "idle"
    assert len(queued) == 1


@pytest.fixture
def retry_scan(page, monkeypatch):
    import winpodx.gui._main_window_apps as apps_mod

    host = page([], cls=_CrudHarness)
    queued: list[tuple[int, Callable[[], None]]] = []
    failures: list[tuple[str, str]] = []
    monkeypatch.setattr(apps_mod, "QThread", _FakeThread)
    monkeypatch.setattr(apps_mod, "DiscoveryWorker", _FakeWorker)
    monkeypatch.setattr(apps_mod, "show_toast", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        apps_mod.QTimer, "singleShot", lambda delay, callback: queued.append((delay, callback))
    )
    monkeypatch.setattr(
        host, "_show_refresh_failure_dialog", lambda kind, detail: failures.append((kind, detail))
    )
    host._refresh_was_automatic = True
    return host, queued, failures


@pytest.mark.parametrize(
    "kind", ["timeout", "session_disconnected", "agent_unavailable", "pod_not_running"]
)
def test_retry_callback_starts_automatic_scan_when_failure_is_transient(retry_scan, kind) -> None:
    # Given an automatic first-boot scan with no applications yet.
    host, queued, failures = retry_scan
    host._on_refresh_failed(kind, "guest still starting")
    delay, callback = queued.pop()
    # When the scheduled delay expires.
    callback()
    # Then the real refresh entry point owns one automatic worker.
    assert delay == 60_000
    assert host._refresh_state == "scanning"
    assert host._refresh_was_automatic is True
    assert host._refresh_worker.thread is host._refresh_thread
    assert host._refresh_thread.started_count == 1
    assert failures == []


@pytest.mark.parametrize("populated", [False, True])
def test_retry_callback_does_not_scan_when_pod_stops_or_apps_arrive(retry_scan, populated) -> None:
    # Given a scheduled first-boot retry whose prerequisites changed.
    host, queued, _failures = retry_scan
    host._on_refresh_failed("timeout", "guest still starting")
    host.apps = [_app("word")] if populated else []
    host._pod_state = "running" if populated else "stopped"
    # When the old callback runs.
    queued.pop()[1]()
    # Then it does not create a worker or leave automatic origin armed.
    assert host._refresh_thread is None
    assert host._discovery_automatic is False


def test_manual_refresh_does_not_inherit_pending_automatic_origin(retry_scan) -> None:
    # Given a pending automatic retry.
    host, queued, _failures = retry_scan
    host._on_refresh_failed("timeout", "guest still starting")
    callback = queued.pop()[1]
    # When the user clicks Refresh Apps before the delay expires.
    host.refresh_btn.click()
    # Then it is manual and the old callback cannot replace its worker.
    thread = host._refresh_thread
    assert thread is not None
    assert host._refresh_was_automatic is False
    callback()
    assert host._refresh_thread is thread


def test_manual_failure_cancels_old_retry_after_worker_cleanup(retry_scan) -> None:
    # Given a manual scan that superseded a scheduled automatic retry.
    host, queued, failures = retry_scan
    host._on_refresh_failed("timeout", "boot")
    callback = queued.pop()[1]
    host._on_refresh_apps()
    host._on_refresh_failed("timeout", "manual failure")
    host._cleanup_refresh_worker()
    # When the stale timer fires after the manual worker has gone.
    callback()
    # Then no scan restarts, and the manual failure is actionable.
    assert host._refresh_thread is None
    delay, show_failure = queued.pop()
    assert delay == 0
    show_failure()
    assert failures == [("timeout", "manual failure")]


@pytest.mark.parametrize("count", [0, 2])
def test_success_resets_budget_and_cancels_pending_retry(retry_scan, monkeypatch, count) -> None:
    # Given a pending retry, including success that discovers zero apps.
    host, queued, _failures = retry_scan
    host._on_refresh_failed("timeout", "boot")
    callback = queued.pop()[1]
    host._auto_discovery_attempts = 3
    monkeypatch.setattr("winpodx.gui._main_window_apps.list_available_apps", lambda: [])
    # When discovery succeeds before the stale callback runs.
    host._on_refresh_succeeded(count)
    callback()
    # Then the budget and origin reset without launching another worker.
    assert host._auto_discovery_attempts == 0
    assert host._refresh_was_automatic is False
    assert host._discovery_automatic is False
    assert host._refresh_thread is None


@pytest.mark.parametrize(
    "kind",
    ["script_failed", "bad_json", "script_missing", "truncated", "module_missing", "unexpected"],
)
def test_permanent_automatic_failure_shows_dialog_without_retry(retry_scan, kind) -> None:
    # Given an automatic scan that fails permanently.
    host, queued, failures = retry_scan
    # When the error is delivered and its deferred dialog executes.
    host._on_refresh_failed(kind, "permanent failure")
    delay, callback = queued.pop()
    callback()
    # Then no retry or automatic origin survives the failure.
    assert delay == 0
    assert failures == [(kind, "permanent failure")]
    assert host._refresh_thread is None
    assert host._refresh_was_automatic is False
    assert host._discovery_automatic is False


@pytest.mark.parametrize(
    ("kind", "detail"),
    [
        ("pod_not_running", "ERRCONNECT_LOGON_FAILURE"),
        ("pod_not_running", "Authentication failed"),
        ("pod_not_running", "NTSTATUS 0xC000006D"),
        ("timeout", "ERRCONNECT_ACTIVATION_TIMEOUT after authentication failed"),
    ],
)
def test_auth_failure_is_not_retried_when_legacy_kind_looks_transient(
    retry_scan, kind, detail
) -> None:
    # Given the legacy classifier's transient kind for a credential failure.
    host, queued, failures = retry_scan
    # When the worker reports that failure.
    host._on_refresh_failed(kind, detail)
    delay, callback = queued.pop()
    # Then the next callback is an actionable failure, not another scan.
    assert delay == 0
    callback()
    assert failures == [(kind, detail)]
    assert host._refresh_thread is None


@pytest.mark.parametrize("tearing_down", [False, True])
def test_retry_callback_keeps_existing_worker_when_scan_is_busy(retry_scan, tearing_down) -> None:
    # Given a scheduled retry while a different worker is active or joining.
    host, queued, _failures = retry_scan
    host._on_refresh_failed("timeout", "boot")
    thread = _FakeThread(host)
    worker = _FakeWorker()
    host._refresh_thread = thread
    host._refresh_worker = worker
    host._refresh_state = "idle" if tearing_down else "scanning"
    # When the callback runs during the lifecycle guard window.
    queued.pop()[1]()
    # Then neither reference is replaced and pending origin is consumed.
    assert host._refresh_thread is thread
    assert host._refresh_worker is worker
    assert host._discovery_automatic is False


def test_retries_stop_after_five_delays_when_every_scan_times_out(retry_scan) -> None:
    # Given an automatic scan whose actual callbacks keep timing out.
    host, queued, failures = retry_scan
    delays: list[int] = []
    # When every scheduled retry runs and its worker completes unsuccessfully.
    for _ in range(6):
        host._on_refresh_failed("timeout", "boot")
        host._cleanup_refresh_worker()
        delay, callback = queued.pop()
        delays.append(delay)
        callback()
    # Then all five increasing delays are used, followed by one terminal dialog.
    assert delays == [60_000, 120_000, 180_000, 240_000, 300_000, 0]
    assert host._auto_discovery_attempts == 5
    assert host._refresh_thread is None
    assert host._refresh_was_automatic is False
    assert host._discovery_automatic is False
    assert queued == []
    assert failures == [("timeout", "boot")]


@pytest.mark.parametrize("destination", [None, 1, 4])
@pytest.mark.parametrize("fresh", [False, True])
def test_wizard_acceptance_repaints_local_library_before_navigation(
    page, destination, fresh
) -> None:
    from PySide6.QtWidgets import QDialog, QLabel

    from winpodx.gui._main_window_nav import NavigationMixin
    from winpodx.gui._main_window_pod import PodStatusMixin
    from winpodx.gui.app_dialog import save_app_profile

    # Given an empty rendered list and locally registered setup results.
    host = page([], cls=_CrudHarness)
    host._set_view("list")
    host.search_box.setText("stale search")
    for name in ("word", "calc"):
        save_app_profile({"name": name, "full_name": name.title(), "executable": f"C:\\{name}.exe"})
    host._first_run_wizard = SimpleNamespace(
        open_apps=destination == 1, open_terminal=destination == 4, setup_succeeded=True
    )
    host._first_install_pending = fresh
    host._refresh_pod_status = lambda: None
    host._refresh_update_status = lambda: None
    host._refresh_dashboard = lambda: None
    host._refresh_info = lambda: None
    # When the wizard accepts and a fresh install receives post-success health.
    NavigationMixin._on_first_run_wizard_finished(host, QDialog.DialogCode.Accepted)
    if fresh:
        assert host.apps == []
        PodStatusMixin._on_first_install_health_checked(host, True)
    # Then real list widgets, search and count reflect setup, even without navigation.
    assert _tile_count(host) == 2
    labels = [label.text() for label in host._page.findChildren(QLabel)]
    assert "Word" in labels and "Calc" in labels
    assert host.search_box.text() == ""
    assert host.app_count_label.text() == "2 of 2 apps"
    assert host.switched == ([] if destination is None else [destination])
    assert host._first_install_pending is False
    host.close()


def test_app_dialog_result_trims_fields_and_splits_lists() -> None:
    from winpodx.gui.app_dialog import AppProfileDialog

    _ensure_qapp()
    dlg = AppProfileDialog(
        name=" word ",
        full_name=" Microsoft Word ",
        executable=" C:\\Word\\word.exe ",
        categories=" Office, Productivity, ",
        mime_types=" application/msword, text/plain ",
    )

    result = dlg.get_result()

    assert result["name"] == "word"
    assert result["categories"] == ["Office", "Productivity"]
    assert result["mime_types"] == ["application/msword", "text/plain"]


def test_app_dialog_rejects_traversal_name_before_accept(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    from winpodx.gui.app_dialog import AppProfileDialog

    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda _parent, title, _message: warnings.append(title)),
    )
    dlg = AppProfileDialog(
        name="../etc/passwd",
        full_name="Exploit",
        executable="C:\\Windows\\notepad.exe",
    )

    dlg._on_accept()

    assert warnings
    assert dlg.result() == 0


def test_app_dialog_missing_required_field_never_accepts(monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    from winpodx.gui.app_dialog import AppProfileDialog

    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda _parent, title, _message: warnings.append(title)),
    )
    dlg = AppProfileDialog(name="word", full_name="", executable="C:\\word.exe")

    dlg._on_accept()

    assert warnings
    assert dlg.result() == 0


def test_app_dialog_valid_fields_accept_without_warning() -> None:
    from PySide6.QtWidgets import QDialog

    from winpodx.gui.app_dialog import AppProfileDialog

    dlg = AppProfileDialog(
        name="word",
        full_name="Microsoft Word",
        executable="C:\\Word\\word.exe",
    )

    dlg._on_accept()

    assert dlg.result() == QDialog.DialogCode.Accepted


def test_app_dialog_custom_icon_picker_records_supported_file(monkeypatch, tmp_path) -> None:
    from PySide6.QtWidgets import QFileDialog

    from winpodx.gui.app_dialog import AppProfileDialog

    icon = tmp_path / "picked.svg"
    icon.write_text("<svg/>", encoding="utf-8")
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileName",
        staticmethod(lambda *a, **k: (str(icon), "Images")),
    )
    dlg = AppProfileDialog(name="word", full_name="Word", executable="C:\\word.exe")

    dlg._on_choose_icon()

    assert dlg.chosen_icon_path() == str(icon)


# ----- Win11 Start-menu chrome (Phase 3a-2) ------------------------------


def test_library_page_exposes_pinned_heading_and_all_apps_button(page) -> None:
    from PySide6.QtWidgets import QLabel, QPushButton

    host = page([_app("word")])

    heading = host._page.findChild(QLabel, "pinnedHeading")
    button = host._page.findChild(QPushButton, "allAppsButton")
    assert heading is not None
    assert button is not None


def test_library_search_box_is_win11_nav_search(page) -> None:
    from winpodx.gui import theme

    host = page([_app("word")])

    assert host.search_box.minimumHeight() >= 32
    ss = host.search_box.styleSheet()
    assert "QLineEdit#navSearch" in ss
    assert theme.C.SURFACE2 in ss or "border:" in ss


def test_app_tile_stylesheet_uses_start_tile_and_focus_ring() -> None:
    from winpodx.gui import theme
    from winpodx.gui._main_window_library import _AppTile

    _ensure_qapp()
    tile = _AppTile(_app("word"), on_launch=lambda _a: None, on_menu=lambda _a, _p: None)

    ss = tile.styleSheet()
    assert "QFrame#appTileBtn:focus" in ss
    assert theme.START_TILE.strip() in ss


def test_refresh_running_strip_builds_recommended_rows(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QFrame

    import winpodx.gui._main_window_library as lib
    from winpodx.core.process import TrackedProcess

    monkeypatch.setattr(
        lib,
        "list_active_sessions",
        lambda: [TrackedProcess(app_name="word", pid=1)],
    )
    host = page([_app("word", "Microsoft Word")])
    host._refresh_running_strip()

    rows = [
        host._running_row.itemAt(i).widget()
        for i in range(host._running_row.count())
        if host._running_row.itemAt(i).widget() is not None
    ]
    assert rows
    assert all(isinstance(w, QFrame) and w.objectName() == "recommendedRow" for w in rows)


def test_recommended_row_is_keyboard_accessible_and_launches_once(page) -> None:
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent

    host = page([_app("word", "Microsoft Word")])
    row = host._make_recommended_row("Recent", host.apps[0], "word")

    assert row.focusPolicy() == Qt.FocusPolicy.StrongFocus
    assert row.accessibleName() == "Microsoft Word"
    row.keyPressEvent(
        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    )
    assert host.launched == ["word"]


def test_recommended_rows_keep_their_height_when_the_page_is_shown(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    import winpodx.gui._main_window_library as lib
    from winpodx.core.process import TrackedProcess
    from winpodx.gui import launcher_state

    # Given
    apps = [_app(n, n.title()) for n in ("word", "calc", "paint", "notepad")]
    monkeypatch.setattr(lib, "list_active_sessions", lambda: [TrackedProcess("word", pid=1)])
    monkeypatch.setattr(launcher_state, "get_recent", lambda: ["calc", "paint", "notepad"])
    host = page(apps)

    # When
    host.resize(780, 720)
    host.show()
    host._refresh_running_strip()
    QApplication.processEvents()
    rows = [
        host._running_row.itemAt(i).widget()
        for i in range(host._running_row.count())
        if host._running_row.itemAt(i).widget() is not None
    ]
    rects = [r.geometry() for r in rows]

    # Then
    assert len(rows) == 4
    assert all(r.height() >= 40 for r in rects)
    assert all(not a.intersects(b) for i, a in enumerate(rects) for b in rects[i + 1 :])
    assert host._running_section.height() >= 4 * 40 + 3 * 4
    section_bottom = host._running_section.geometry().bottom()
    siblings = host._running_section.parentWidget().layout()
    below = [
        siblings.itemAt(i).widget()
        for i in range(siblings.indexOf(host._running_section) + 1, siblings.count())
        if siblings.itemAt(i).widget() is not None and not siblings.itemAt(i).widget().isHidden()
    ]
    assert below
    assert all(w.geometry().top() > section_bottom for w in below)
    host.close()


def test_restyle_library_swaps_search_surface_with_scheme(page) -> None:
    from winpodx.gui import theme

    host = page([_app("word")])
    previous = theme.current_scheme()
    try:
        theme.rebuild("light")
        host._restyle_library()
        assert "#FFFFFF" in host.search_box.styleSheet()

        theme.rebuild("dark")
        host._restyle_library()
        assert "#2B2B2B" in host.search_box.styleSheet()
    finally:
        theme.rebuild(previous)


def test_app_tiles_in_a_grid_do_not_intersect() -> None:
    from PySide6.QtWidgets import QApplication, QGridLayout, QLabel, QWidget

    from winpodx.gui._main_window_library import _AppTile

    _ensure_qapp()
    names = [
        "Microsoft Word",
        "Microsoft Excel",
        "PowerPoint",
        "Notepad",
        "Paint",
        "Calculator",
    ]
    host = QWidget()
    grid = QGridLayout(host)
    grid.setHorizontalSpacing(12)
    grid.setVerticalSpacing(12)
    for col in range(3):
        grid.setColumnStretch(col, 1)
    tiles = []
    for i, name in enumerate(names):
        tile = _AppTile(
            _app(f"a{i}", name),
            on_launch=lambda _a: None,
            on_menu=lambda _a, _p: None,
        )
        grid.addWidget(tile, i // 3, i % 3)
        tiles.append(tile)
    host.resize(600, 400)
    host.show()
    QApplication.processEvents()

    rects = [tile.geometry() for tile in tiles]
    for i, left in enumerate(rects):
        for right in rects[i + 1 :]:
            assert not left.intersects(right)
    for tile in tiles:
        label = next(child for child in tile.findChildren(QLabel) if child.width() == 104)
        assert tile.height() >= 32 + label.height() + 16
        assert tile.rect().contains(label.geometry())
        assert tile.width() >= 104
    host.close()


def test_library_rebuild_leaves_no_visible_orphan_tiles(page) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication, QGridLayout

    from winpodx.gui import launcher_state
    from winpodx.gui._main_window_library import _AppTile

    apps = [_app(f"a{i}", f"App {i} Title") for i in range(6)]
    host = page(apps)
    for app in apps[:4]:
        launcher_state.pin(app.name)
    host._page.setParent(host)
    host.pages = host
    host.resize(800, 600)
    host.show()
    host._refresh_launcher_home()
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    pinned = [
        host._pinned_row.itemAt(i).widget()
        for i in range(host._pinned_row.count())
        if isinstance(host._pinned_row.itemAt(i).widget(), _AppTile)
    ]
    all_apps: list[_AppTile] = []
    for i in range(host.app_list_layout.count()):
        item = host.app_list_layout.itemAt(i)
        widget = item.widget() if item is not None else None
        if widget is None or not isinstance(widget.layout(), QGridLayout):
            continue
        grid = widget.layout()
        all_apps.extend(
            grid.itemAt(j).widget()
            for j in range(grid.count())
            if isinstance(grid.itemAt(j).widget(), _AppTile)
        )
    laid_out = pinned + all_apps
    visible = [
        tile
        for tile in host._page.findChildren(_AppTile)
        if not tile.isHidden() and tile.width() > 0 and tile.height() > 0
    ]
    assert set(visible) <= set(laid_out)
    for group in (pinned, all_apps):
        for i, left in enumerate(group):
            for right in group[i + 1 :]:
                assert not left.geometry().intersects(right.geometry())
    host.close()


def _pinned_tiles(host):
    from winpodx.gui._main_window_library import _AppTile

    return [
        host._pinned_row.itemAt(i).widget()
        for i in range(host._pinned_row.count())
        if isinstance(host._pinned_row.itemAt(i).widget(), _AppTile)
    ]


def test_pinned_grid_uses_five_columns_at_content_width_740(page, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    import winpodx.gui._main_window_library as lib
    from winpodx.core.process import TrackedProcess
    from winpodx.gui import launcher_state

    monkeypatch.setattr(lib, "list_active_sessions", lambda: [TrackedProcess(app_name="a0", pid=1)])
    apps = [_app(f"a{i}", f"App {i} Title") for i in range(5)]
    host = page(apps)
    for app in apps:
        launcher_state.pin(app.name)
    host._page.setParent(host)
    host.pages = host
    host.setFixedSize(740, 720)
    host._page.setFixedWidth(740)
    host.show()
    host._refresh_launcher_home()
    QApplication.processEvents()

    tiles = _pinned_tiles(host)
    assert len(tiles) == 5
    ys = {tile.geometry().y() for tile in tiles}
    assert len(ys) == 1
    wrap = host._pinned_row.parentWidget()
    assert wrap is not None
    assert wrap.height() >= max(t.height() for t in tiles)
    host.close()


def test_pinned_grid_wraps_to_two_rows_at_content_width_420(page) -> None:
    from PySide6.QtWidgets import QApplication

    from winpodx.gui import launcher_state

    apps = [_app(f"a{i}", f"App {i} Title") for i in range(5)]
    host = page(apps)
    for app in apps:
        launcher_state.pin(app.name)
    host._page.setParent(host)
    host.pages = host
    host.setFixedSize(420, 720)
    host._page.setFixedWidth(420)
    host.show()
    host._refresh_launcher_home()
    QApplication.processEvents()

    tiles = _pinned_tiles(host)
    assert len(tiles) == 5
    ys = sorted({tile.geometry().y() for tile in tiles})
    assert len(ys) == 2
    wrap = host._pinned_row.parentWidget()
    assert wrap is not None
    assert wrap.height() >= 2 * max(t.height() for t in tiles) + 8
    for i, left in enumerate(tiles):
        for right in tiles[i + 1 :]:
            assert not left.geometry().intersects(right.geometry())
    host.close()


def _hex_rgb(value: str) -> tuple[int, int, int]:
    raw = value.lstrip("#")
    return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))


def _color_near(pixel, target: tuple[int, int, int], *, tol: int = 45) -> bool:
    return (
        abs(pixel.red() - target[0]) <= tol
        and abs(pixel.green() - target[1]) <= tol
        and abs(pixel.blue() - target[2]) <= tol
    )


def test_app_tile_running_dot_paints_green_at_icon_bottom_right() -> None:
    from PySide6.QtWidgets import QApplication, QLabel

    from winpodx.gui._main_window_library import _AppTile
    from winpodx.gui.theme import C

    _ensure_qapp()
    tile = _AppTile(
        _app("word", "Microsoft Word"),
        on_launch=lambda _a: None,
        on_menu=lambda _a, _p: None,
    )
    tile.set_running(True)
    tile.show()
    QApplication.processEvents()

    dot = tile.findChild(QLabel, "runningDot")
    assert dot is not None
    assert not dot.isHidden()
    image = dot.grab().toImage()
    center = image.pixelColor(image.width() // 2, image.height() // 2)
    assert _color_near(center, _hex_rgb(C.GREEN))

    tile.set_running(False)
    assert dot.isHidden()
    tile.close()


def test_list_row_is_48px_with_32px_launch_button(page) -> None:
    from PySide6.QtWidgets import QApplication, QPushButton

    from winpodx.gui.theme import CONTROL_HEIGHT_W11

    host = page([_app("word", "Microsoft Word")])
    tile = host._make_app_tile(host.apps[0])
    tile.show()
    QApplication.processEvents()

    assert tile.height() == 48
    launch = tile.findChild(QPushButton, "launchBtn")
    assert launch is not None
    assert f"min-height: {CONTROL_HEIGHT_W11}px" in launch.styleSheet()
    assert launch.height() <= CONTROL_HEIGHT_W11 + 2
    tile.close()


def test_recommended_row_caption_is_running_or_recent(page) -> None:
    from PySide6.QtWidgets import QLabel

    from winpodx.core.i18n import tr

    host = page([_app("word", "Microsoft Word")])
    running = host._make_recommended_row(tr("Running"), host.apps[0], "word")
    recent = host._make_recommended_row(tr("Recent"), host.apps[0], "word")

    running_captions = [lbl.text() for lbl in running.findChildren(QLabel)]
    recent_captions = [lbl.text() for lbl in recent.findChildren(QLabel)]
    assert tr("Running") in running_captions
    assert tr("Recent") in recent_captions


def test_empty_state_refresh_apps_routes_to_on_refresh_apps(page) -> None:
    from PySide6.QtWidgets import QPushButton

    from winpodx.core.config import Config
    from winpodx.core.i18n import tr

    host = page([])
    host.cfg = Config()
    host.cfg.pod.initialized = True
    host._pod_state = "running"
    routed: list[int] = []
    host._on_refresh_apps = lambda: routed.append(1)

    panel = host._make_empty_state()
    buttons = panel.findChildren(QPushButton)
    assert len(buttons) == 1
    assert buttons[0].text() == tr("Refresh Apps")
    buttons[0].click()
    assert routed == [1]


def test_category_chips_append_counts_and_selected_uses_accent_stroke(page) -> None:
    from winpodx.gui import theme

    host = page(
        [
            _app("word", categories=["Office"]),
            _app("excel", categories=["Office"]),
            _app("gimp", categories=["Graphics"]),
        ]
    )
    labels = [b.text() for b in host._category_btns]
    assert labels[0] == "All 3"
    assert "Office 2" in labels
    assert "Graphics 1" in labels
    office = next(b for b in host._category_btns if b.property("category") == "Office")
    office.click()
    assert office.isChecked()
    assert theme.C.BLUE in office.styleSheet()
    assert "border-bottom" in office.styleSheet()


def test_library_page_show_focuses_search(page) -> None:
    from PySide6.QtGui import QShowEvent
    from PySide6.QtWidgets import QApplication

    host = page([_app("word")])
    host._page.setParent(host)
    host.show()
    QApplication.processEvents()
    host._page.showEvent(QShowEvent())
    QApplication.processEvents()

    assert host.search_box.hasFocus()
