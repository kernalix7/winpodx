# SPDX-License-Identifier: MIT
"""Tests for app management.

v0.1.9 dropped the bundled profile set entirely; the loader now sources
only from `discovered_apps_dir` and `user_apps_dir`. The previous suite's
`bundled_apps_dir` tests were removed alongside that helper.
"""

from base64 import b64decode

import pytest

from winpodx.core.app import discovered_apps_dir, list_available_apps, load_app, user_apps_dir

_APP_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
)


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("name", "bad\n"),
        ("name", []),
        ("full_name", "bad\nName"),
        ("executable", 'C:\\bad"name.exe'),
        ("executable", "C:\\bad,name.exe"),
        ("executable", "C:\\bad|name.exe"),
        ("executable", "||bad|alias"),
        ("executable", "||"),
        ("executable", "C:\\bad\tname.exe"),
        ("executable", []),
    ],
)
def test_load_app_skips_profiles_with_unsafe_fields(tmp_path, field, invalid):
    from winpodx.utils.toml_writer import dumps

    profile = {"name": "test", "full_name": "Test", "executable": "C:\\app.exe"}
    profile[field] = invalid
    (tmp_path / "app.toml").write_text(dumps(profile), encoding="utf-8")
    assert load_app(tmp_path) is None


def test_load_app_accepts_comma_in_display_name_and_remoteapp_alias(tmp_path):
    (tmp_path / "app.toml").write_text(
        'name = "example"\nfull_name = "Example, Inc."\nexecutable = "||example"\n',
        encoding="utf-8",
    )
    app = load_app(tmp_path)
    assert app is not None
    assert app.full_name == "Example, Inc."
    assert app.executable == "||example"


def test_load_app(tmp_path):
    app_dir = tmp_path / "test-app"
    app_dir.mkdir()

    toml = app_dir / "app.toml"
    toml.write_text(
        'name = "test"\n'
        'full_name = "Test App"\n'
        'executable = "C:\\\\test\\\\app.exe"\n'
        'categories = ["Utility"]\n'
        'mime_types = ["text/plain"]\n'
    )

    app = load_app(app_dir)
    assert app is not None
    assert app.name == "test"
    assert app.full_name == "Test App"
    assert app.executable == "C:\\test\\app.exe"
    assert app.categories == ["Utility"]
    assert app.mime_types == ["text/plain"]
    # v0.1.9: source defaults to "user" when the TOML doesn't declare one.
    assert app.source == "user"
    # #421/#694: url_schemes defaults to [] when absent.
    assert app.url_schemes == []


def test_load_app_reads_url_schemes(tmp_path):
    app_dir = tmp_path / "outlook"
    app_dir.mkdir()
    (app_dir / "app.toml").write_text(
        'name = "outlook"\n'
        'full_name = "Outlook"\n'
        'executable = "C:\\\\o.exe"\n'
        'url_schemes = ["mailto", "webcal"]\n'
    )
    app = load_app(app_dir)
    assert app is not None
    assert app.url_schemes == ["mailto", "webcal"]


def test_load_app_default_source_can_be_overridden(tmp_path):
    app_dir = tmp_path / "discovered-app"
    app_dir.mkdir()
    (app_dir / "app.toml").write_text(
        'name = "found"\nfull_name = "Found"\nexecutable = "C:\\\\f.exe"\n'
    )
    app = load_app(app_dir, default_source="discovered")
    assert app is not None
    assert app.source == "discovered"


def test_load_app_missing(tmp_path):
    app = load_app(tmp_path / "nonexistent")
    assert app is None


# --- #692: per-app RDP overrides ([rdp] table in app.toml) ----------------


def test_load_app_parses_rdp_overrides(tmp_path):
    app_dir = tmp_path / "heavy-app"
    app_dir.mkdir()
    (app_dir / "app.toml").write_text(
        'name = "heavy-app"\n'
        'full_name = "Heavy App"\n'
        'executable = "C:\\\\h.exe"\n'
        "\n"
        "[rdp]\n"
        "scale = 140\n"
        'extra_flags = "-gfx /gdi:sw"\n'
        'multimon = "off"\n'
    )
    app = load_app(app_dir)
    assert app is not None
    assert app.rdp_overrides == {
        "scale": 140,
        "extra_flags": "-gfx /gdi:sw",
        "multimon": "off",
    }


def test_load_app_rdp_overrides_absent_is_empty(tmp_path):
    app_dir = tmp_path / "plain"
    app_dir.mkdir()
    (app_dir / "app.toml").write_text(
        'name = "plain"\nfull_name = "Plain"\nexecutable = "C:\\\\p.exe"\n'
    )
    app = load_app(app_dir)
    assert app is not None
    assert app.rdp_overrides == {}


def test_load_app_rdp_overrides_drops_unknown_and_invalid(tmp_path):
    app_dir = tmp_path / "messy"
    app_dir.mkdir()
    (app_dir / "app.toml").write_text(
        'name = "messy"\nfull_name = "Messy"\nexecutable = "C:\\\\m.exe"\n'
        "\n"
        "[rdp]\n"
        "scale = 9999\n"  # clamped to 500
        'multimon = "sideways"\n'  # invalid -> dropped
        "port = 1\n"  # unknown key -> dropped
        "dpi = 200\n"  # unknown key -> dropped
    )
    app = load_app(app_dir)
    assert app is not None
    assert app.rdp_overrides == {"scale": 500}


def test_load_app_rdp_scale_clamped_low(tmp_path):
    app_dir = tmp_path / "tiny"
    app_dir.mkdir()
    (app_dir / "app.toml").write_text(
        'name = "tiny"\nfull_name = "Tiny"\nexecutable = "C:\\\\t.exe"\n'
        "\n[rdp]\nscale = 10\n"  # clamped up to 100
    )
    app = load_app(app_dir)
    assert app is not None
    assert app.rdp_overrides == {"scale": 100}


def test_load_app_rdp_garbage_does_not_raise(tmp_path):
    # A hostile / malformed [rdp] table must never crash load_app: wrong types
    # everywhere, a bool for scale, a list for extra_flags.
    app_dir = tmp_path / "hostile"
    app_dir.mkdir()
    (app_dir / "app.toml").write_text(
        'name = "hostile"\nfull_name = "Hostile"\nexecutable = "C:\\\\x.exe"\n'
        "\n[rdp]\nscale = true\nextra_flags = [1, 2, 3]\nmultimon = 5\n"
    )
    app = load_app(app_dir)
    assert app is not None
    assert app.rdp_overrides == {}


def test_parse_rdp_overrides_non_dict_is_empty():
    from winpodx.core.app import parse_rdp_overrides

    assert parse_rdp_overrides(None) == {}
    assert parse_rdp_overrides("not a table") == {}
    assert parse_rdp_overrides(42) == {}


def test_set_app_rdp_override_roundtrip(monkeypatch, tmp_path):
    import winpodx.core.app as app_mod
    from winpodx.core.app import set_app_rdp_override

    monkeypatch.setattr(app_mod, "user_apps_dir", lambda: tmp_path / "apps")
    monkeypatch.setattr(app_mod, "discovered_apps_dir", lambda: tmp_path / "discovered")
    app_dir = tmp_path / "apps" / "word"
    app_dir.mkdir(parents=True)
    (app_dir / "app.toml").write_text(
        'name = "word"\nfull_name = "Word"\nexecutable = "C:\\\\w.exe"\n'
    )

    app = set_app_rdp_override("word", "scale", 140)
    assert app is not None
    assert app.rdp_overrides == {"scale": 140}
    # A rejected value (out-of-type) is a no-op error, not a silent write.
    assert set_app_rdp_override("word", "multimon", "nope") is None
    # Clearing the last key drops the [rdp] table entirely.
    app = set_app_rdp_override("word", "scale", None)
    assert app is not None
    assert app.rdp_overrides == {}
    assert "[rdp]" not in (app_dir / "app.toml").read_text()


def test_user_and_discovered_dirs_under_xdg_data_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    user = user_apps_dir()
    discovered = discovered_apps_dir()
    assert "winpodx" in str(user)
    assert "winpodx" in str(discovered)
    assert user != discovered


def test_list_available_apps_empty_when_no_dirs(monkeypatch, tmp_path):
    """Fresh install: discovered + user dirs missing -> empty list, not crash."""
    import winpodx.core.app as app_mod

    monkeypatch.setattr(app_mod, "discovered_apps_dir", lambda: tmp_path / "missing-d")
    monkeypatch.setattr(app_mod, "user_apps_dir", lambda: tmp_path / "missing-u")
    assert list_available_apps() == []


def test_list_available_apps_user_overrides_discovered(monkeypatch, tmp_path):
    """When the same slug appears in both dirs the user-authored entry wins."""
    import winpodx.core.app as app_mod

    discovered = tmp_path / "discovered"
    user = tmp_path / "user"
    discovered.mkdir()
    user.mkdir()

    for root, full_name in [(discovered, "Discovered Word"), (user, "User Word")]:
        d = root / "word"
        d.mkdir()
        (d / "app.toml").write_text(
            f'name = "word"\nfull_name = "{full_name}"\nexecutable = "C:\\\\w.exe"\n'
        )

    monkeypatch.setattr(app_mod, "discovered_apps_dir", lambda: discovered)
    monkeypatch.setattr(app_mod, "user_apps_dir", lambda: user)
    apps = list_available_apps()
    assert len(apps) == 1
    assert apps[0].full_name == "User Word"
    assert apps[0].source == "user"


# -- hide / show (set_app_hidden) -----------------------------------------


def _write_app(d, name="myapp"):
    (d / name).mkdir(parents=True)
    (d / name / "app.toml").write_text(
        f'name = "{name}"\nfull_name = "My App"\nexecutable = "C:\\\\a.exe"\n'
    )


def test_set_app_hidden_toggles_toml_and_desktop(monkeypatch, tmp_path):
    import winpodx.core.app as app_mod
    import winpodx.desktop.entry as entry_mod
    import winpodx.desktop.icons as icons_mod

    user = tmp_path / "user"
    _write_app(user)
    monkeypatch.setattr(app_mod, "user_apps_dir", lambda: user)
    monkeypatch.setattr(app_mod, "discovered_apps_dir", lambda: tmp_path / "discovered")
    calls: list = []
    monkeypatch.setattr(entry_mod, "remove_desktop_entry", lambda n: calls.append(("rm", n)))
    monkeypatch.setattr(entry_mod, "install_desktop_entry", lambda a: calls.append(("add", a.name)))
    monkeypatch.setattr(icons_mod, "update_icon_cache", lambda: None)

    app = app_mod.set_app_hidden("myapp", True)
    assert app is not None and app.hidden is True
    assert "hidden = true" in (user / "myapp" / "app.toml").read_text()
    assert ("rm", "myapp") in calls  # dropped from the Linux menu

    app = app_mod.set_app_hidden("myapp", False)
    assert app is not None and app.hidden is False
    assert "hidden = false" in (user / "myapp" / "app.toml").read_text()
    assert ("add", "myapp") in calls  # re-added to the Linux menu


def test_show_discovered_app_never_reinstalls_cached_svg(monkeypatch, tmp_path):
    from winpodx.core import app
    from winpodx.desktop import entry, icons

    discovered = tmp_path / "discovered"
    _write_app(discovered)
    app_dir = discovered / "myapp"
    profile = app_dir / "app.toml"
    profile.write_text(profile.read_text() + 'source = "win32"\n')
    (app_dir / "icon.svg").write_text("<svg/>")
    monkeypatch.setattr(app, "user_apps_dir", lambda: tmp_path / "user")
    monkeypatch.setattr(app, "discovered_apps_dir", lambda: discovered)
    monkeypatch.setattr(entry, "remove_desktop_entry", lambda _name: None)
    monkeypatch.setattr(icons, "update_icon_cache", lambda: None)
    installed = []
    monkeypatch.setattr(entry, "install_desktop_entry", installed.append)

    assert app.set_app_hidden("myapp", True).hidden
    shown = app.set_app_hidden("myapp", False)
    assert installed == [shown]
    assert shown is not None and shown.source == "discovered" and not shown.icon_path


def test_set_app_hidden_not_found(monkeypatch, tmp_path):
    import winpodx.core.app as app_mod

    monkeypatch.setattr(app_mod, "user_apps_dir", lambda: tmp_path / "u")
    monkeypatch.setattr(app_mod, "discovered_apps_dir", lambda: tmp_path / "d")
    assert app_mod.set_app_hidden("ghost", True) is None


def test_set_app_hidden_rejects_bad_name(monkeypatch, tmp_path):
    import winpodx.core.app as app_mod

    monkeypatch.setattr(app_mod, "user_apps_dir", lambda: tmp_path / "u")
    monkeypatch.setattr(app_mod, "discovered_apps_dir", lambda: tmp_path / "d")
    assert app_mod.set_app_hidden("../etc", True) is None
    assert app_mod.set_app_hidden("a/b", True) is None
    assert app_mod._find_app_dir("..") is None


def test_cli_app_hide_dispatch(monkeypatch):
    import argparse

    from winpodx.cli import app as app_cli

    calls: list = []
    monkeypatch.setattr(
        "winpodx.core.app.set_app_hidden",
        lambda name, hidden: (
            calls.append((name, hidden))
            or type("A", (), {"hidden": hidden, "full_name": name, "name": name})()
        ),
    )
    app_cli.handle_app(argparse.Namespace(app_command="hide", name="myapp"))
    app_cli.handle_app(argparse.Namespace(app_command="show", name="myapp"))
    assert calls == [("myapp", True), ("myapp", False)]


# --- #514: deleting a discovered profile (delete worked only on user/) -------


def test_suppress_slug_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import (
        suppress_app_slug,
        suppressed_app_slugs,
        unsuppress_app_slug,
    )

    assert suppressed_app_slugs() == set()
    suppress_app_slug("notepad")
    suppress_app_slug("notepad")  # idempotent
    suppress_app_slug("calc")
    assert suppressed_app_slugs() == {"notepad", "calc"}
    # path-traversal / junk slugs are ignored
    suppress_app_slug("../evil")
    assert "../evil" not in suppressed_app_slugs()
    unsuppress_app_slug("notepad")
    assert suppressed_app_slugs() == {"calc"}


def test_delete_app_profile_removes_discovered(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir
    from winpodx.gui.app_dialog import delete_app_profile

    disc = data_dir() / "discovered" / "ghostapp"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text('name = "ghostapp"\n', encoding="utf-8")

    assert delete_app_profile("ghostapp") is True  # found in discovered/
    assert not disc.exists()


def test_persist_discovered_skips_suppressed(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core import discovery as disc_mod
    from winpodx.core.app import suppress_app_slug

    root = tmp_path / "discovered"  # passed explicitly via target_dir
    suppress_app_slug("junkapp")

    apps = [
        disc_mod.DiscoveredApp(name="realapp", full_name="Real App", executable="C:\\r.exe"),
        disc_mod.DiscoveredApp(name="junkapp", full_name="Junk", executable="C:\\j.exe"),
    ]
    disc_mod.persist_discovered(apps, target_dir=root)

    assert (root / "realapp" / "app.toml").exists()
    assert not (root / "junkapp").exists()  # suppressed → not re-created


# -- icon preservation across edits (#530) --------------------------------


def test_user_override_inherits_discovered_icon(monkeypatch, tmp_path):
    """A user override with no icon file inherits the discovered profile's icon
    (so editing name/MIME doesn't reset it to the fallback letter glyph) (#530)."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir, list_available_apps

    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text(
        'name = "word"\nfull_name = "Word"\nexecutable = "C:\\\\w.exe"\n', encoding="utf-8"
    )
    (disc / "icon.png").write_bytes(_APP_PNG)

    user = data_dir() / "apps" / "word"
    user.mkdir(parents=True)
    (user / "app.toml").write_text(
        'name = "word"\nfull_name = "Word (edited)"\nexecutable = "C:\\\\w.exe"\n', encoding="utf-8"
    )  # NO icon file in the override

    apps = list_available_apps()
    assert len(apps) == 1
    assert apps[0].full_name == "Word (edited)"  # user metadata wins
    assert apps[0].icon_path == str(disc / "icon.png")  # inherited the discovered icon


def test_user_override_keeps_its_own_icon(monkeypatch, tmp_path):
    """An override that DOES carry its own icon keeps it (no inherit)."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir, list_available_apps

    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text(
        'name = "word"\nfull_name = "Word"\nexecutable = "C:\\\\w.exe"\n', encoding="utf-8"
    )
    (disc / "icon.svg").write_text("<svg/>", encoding="utf-8")
    user = data_dir() / "apps" / "word"
    user.mkdir(parents=True)
    (user / "app.toml").write_text(
        'name = "word"\nfull_name = "Word"\nexecutable = "C:\\\\w.exe"\n', encoding="utf-8"
    )
    (user / "icon.png").write_text("png", encoding="utf-8")

    apps = list_available_apps()
    assert apps[0].icon_path == str(user / "icon.png")  # its own icon, not the discovered one


def test_preserve_app_icon_copies_on_rename(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir
    from winpodx.gui.app_dialog import preserve_app_icon

    old = data_dir() / "apps" / "oldname"
    old.mkdir(parents=True)
    (old / "icon.svg").write_text("<svg/>", encoding="utf-8")
    (data_dir() / "apps" / "newname").mkdir(parents=True)  # save_app_profile made this

    preserve_app_icon(str(old / "icon.svg"), "newname")
    assert (data_dir() / "apps" / "newname" / "icon.svg").exists()  # carried across the rename


def test_preserve_app_icon_skips_when_discovered_twin(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir
    from winpodx.gui.app_dialog import preserve_app_icon

    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "icon.svg").write_text("<svg/>", encoding="utf-8")
    (data_dir() / "apps" / "word").mkdir(parents=True)

    preserve_app_icon(str(disc / "icon.svg"), "word")
    # NOT copied -- the loader inherits the (fresh) discovered icon instead of
    # freezing a stale copy that a guest-side app update couldn't refresh.
    assert not (data_dir() / "apps" / "word" / "icon.svg").exists()


# -- reset-to-detected + custom icon (#530) -------------------------------


def _patch_desktop_sync(monkeypatch):
    """Stub the best-effort desktop-entry sync and return the call log."""
    import winpodx.desktop.entry as entry_mod
    import winpodx.desktop.icons as icons_mod

    calls: list = []
    monkeypatch.setattr(entry_mod, "remove_desktop_entry", lambda n: calls.append(("rm", n)))
    monkeypatch.setattr(entry_mod, "install_desktop_entry", lambda a: calls.append(("add", a.name)))
    monkeypatch.setattr(icons_mod, "update_icon_cache", lambda: None)
    return calls


def test_reset_app_profile_restores_discovered(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir, reset_app_profile

    calls = _patch_desktop_sync(monkeypatch)

    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text(
        'name = "word"\nfull_name = "Word"\nexecutable = "C:\\\\w.exe"\n', encoding="utf-8"
    )
    (disc / "icon.png").write_bytes(_APP_PNG)

    user = data_dir() / "apps" / "word"
    user.mkdir(parents=True)
    (user / "app.toml").write_text(
        'name = "word"\nfull_name = "Word (edited)"\nexecutable = "C:\\\\w.exe"\n', encoding="utf-8"
    )

    app = reset_app_profile("word")
    assert app is not None
    assert app.full_name == "Word"  # discovered metadata restored
    assert app.source == "discovered"
    assert app.icon_path == str(disc / "icon.png")  # discovered icon returns
    assert not user.exists()  # the override is gone
    assert disc.exists()  # discovered profile untouched
    assert ("add", "word") in calls  # menu re-synced


def test_reset_app_profile_none_without_discovered_twin(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir, reset_app_profile

    _patch_desktop_sync(monkeypatch)
    user = data_dir() / "apps" / "solo"
    user.mkdir(parents=True)
    (user / "app.toml").write_text('name = "solo"\n', encoding="utf-8")

    assert reset_app_profile("solo") is None  # nothing to fall back to
    assert user.exists()  # left untouched (caller should Delete instead)


def test_reset_app_profile_none_without_override(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir, reset_app_profile

    _patch_desktop_sync(monkeypatch)
    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text('name = "word"\n', encoding="utf-8")

    assert reset_app_profile("word") is None  # no user override to discard


def test_reset_app_profile_rejects_bad_name(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import reset_app_profile

    _patch_desktop_sync(monkeypatch)
    assert reset_app_profile("../etc") is None
    assert reset_app_profile("a/b") is None


def test_discovered_profile_exists(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir, discovered_profile_exists

    assert discovered_profile_exists("word") is False
    disc = data_dir() / "discovered" / "word"
    disc.mkdir(parents=True)
    (disc / "app.toml").write_text('name = "word"\n', encoding="utf-8")
    assert discovered_profile_exists("word") is True
    assert discovered_profile_exists("../etc") is False


def test_set_custom_icon_copies_and_drops_other_ext(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir
    from winpodx.gui.app_dialog import set_custom_icon

    user = data_dir() / "apps" / "word"
    user.mkdir(parents=True)
    (user / "icon.svg").write_text("<svg/>", encoding="utf-8")  # an old icon to be replaced

    src = tmp_path / "pick.png"
    src.write_text("png", encoding="utf-8")

    assert set_custom_icon(str(src), "word") is True
    assert (user / "icon.png").exists()  # new icon copied in
    assert not (user / "icon.svg").exists()  # stale svg removed (svg shadows png)


def test_set_custom_icon_rejects_bad_input(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.gui.app_dialog import set_custom_icon

    good = tmp_path / "i.png"
    good.write_text("png", encoding="utf-8")
    assert set_custom_icon(str(good), "../etc") is False  # path traversal
    assert set_custom_icon(str(tmp_path / "missing.png"), "word") is False  # src absent
    bad_ext = tmp_path / "i.gif"
    bad_ext.write_text("gif", encoding="utf-8")
    assert set_custom_icon(str(bad_ext), "word") is False  # unsupported extension


# -- multi-select bulk remove (#530) --------------------------------------


def test_batch_remove_deletes_and_tombstones(monkeypatch, tmp_path):
    """The bulk-remove loop deletes each profile and tombstones discovered ones
    so a sweep can't resurrect them -- driven through the real mixin method on a
    minimal fake host (no full window needed)."""
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from PySide6.QtWidgets import QMessageBox

    from winpodx.core.app import data_dir, suppressed_app_slugs
    from winpodx.gui._main_window_library import LibraryPageMixin

    # excel: discovered-only. word: user override over a discovered twin.
    for root, name in [("discovered", "excel"), ("discovered", "word"), ("apps", "word")]:
        d = data_dir() / root / name
        d.mkdir(parents=True)
        (d / "app.toml").write_text(
            f'name = "{name}"\nfull_name = "{name}"\nexecutable = "C:\\\\x.exe"\n', encoding="utf-8"
        )

    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    )
    import winpodx.desktop.entry as entry_mod

    monkeypatch.setattr(entry_mod, "remove_desktop_entry", lambda n: None)

    host = type("H", (), {})()
    host._selected_names = {"excel", "word"}
    host._select_mode = True
    host.btn_select = type("B", (), {"setChecked": lambda self, v: None})()
    host.info_label = type("L", (), {"setText": lambda self, t: None})()
    host._reload_apps = lambda: None
    host._update_batch_bar = lambda: None

    LibraryPageMixin._on_batch_remove(host)

    assert not (data_dir() / "discovered" / "excel").exists()
    assert not (data_dir() / "apps" / "word").exists()
    assert host._selected_names == set()
    assert host._select_mode is False
    # Parity with single-delete (#514): only an app whose listed source is
    # "discovered" gets tombstoned. "word" resolves to the user override
    # (source="user"), so it is NOT tombstoned -- same as _on_delete_app.
    tomb = suppressed_app_slugs()
    assert "excel" in tomb
    assert "word" not in tomb


def test_batch_remove_aborts_on_no(monkeypatch, tmp_path):
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from PySide6.QtWidgets import QMessageBox

    from winpodx.core.app import data_dir
    from winpodx.gui._main_window_library import LibraryPageMixin

    d = data_dir() / "apps" / "keep"
    d.mkdir(parents=True)
    (d / "app.toml").write_text('name = "keep"\n', encoding="utf-8")

    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
    )
    host = type("H", (), {})()
    host._selected_names = {"keep"}
    host._select_mode = True
    host.btn_select = type("B", (), {"setChecked": lambda self, v: None})()
    host.info_label = type("L", (), {"setText": lambda self, t: None})()
    host._reload_apps = lambda: None
    host._update_batch_bar = lambda: None

    LibraryPageMixin._on_batch_remove(host)
    assert d.exists()  # declined -> nothing removed
    assert host._selected_names == {"keep"}  # selection preserved


def test_batch_hide_hides_selected(monkeypatch, tmp_path):
    """Bulk 'Hide selected' flips every chosen app to hidden=true (#530)."""
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import data_dir, find_app
    from winpodx.gui._main_window_library import LibraryPageMixin

    _patch_desktop_sync(monkeypatch)
    for name in ("word", "excel"):
        d = data_dir() / "apps" / name
        d.mkdir(parents=True)
        (d / "app.toml").write_text(
            f'name = "{name}"\nfull_name = "{name}"\nexecutable = "C:\\\\x.exe"\n', encoding="utf-8"
        )

    host = type("H", (), {})()
    host._selected_names = {"word", "excel"}
    host._displayed_names = {"word", "excel"}
    host._select_mode = True
    host.btn_select = type("B", (), {"setChecked": lambda self, v: None})()
    host.btn_grid = type("G", (), {"setEnabled": lambda self, v: None})()
    host.info_label = type("L", (), {"setText": lambda self, t: None})()
    host._reload_apps = lambda: None
    host._update_batch_bar = lambda: None

    LibraryPageMixin._on_batch_hide(host)
    assert find_app("word").hidden is True
    assert find_app("excel").hidden is True
    assert host._selected_names == set()
    assert host._select_mode is False


# -- restore deleted apps (#530 follow-up) --------------------------------


def test_clear_suppressed_slugs(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import (
        clear_suppressed_slugs,
        suppress_app_slug,
        suppressed_app_slugs,
    )

    assert clear_suppressed_slugs() == 0  # nothing to clear
    suppress_app_slug("paint")
    suppress_app_slug("notepad")
    assert suppressed_app_slugs() == {"paint", "notepad"}
    assert clear_suppressed_slugs() == 2  # both tombstones dropped
    assert suppressed_app_slugs() == set()


def test_restore_deleted_slugs_partial_vs_all(monkeypatch, tmp_path):
    """The GUI restore handler clears all tombstones for a full restore, else
    unsuppresses just the chosen slugs -- driven on a minimal fake host."""
    import pytest

    pytest.importorskip("PySide6")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from winpodx.core.app import suppress_app_slug, suppressed_app_slugs
    from winpodx.gui._main_window_library import LibraryPageMixin

    for s in ("paint", "notepad", "wordpad"):
        suppress_app_slug(s)

    refreshed = []
    host = type("H", (), {})()
    host._on_refresh_apps = lambda: refreshed.append(True)
    host.info_label = type("L", (), {"setText": lambda self, t: None})()

    # partial restore -> only that slug comes off the tombstone list
    LibraryPageMixin._restore_deleted_slugs(host, ["notepad"])
    assert suppressed_app_slugs() == {"paint", "wordpad"}
    assert refreshed == [True]  # re-scan triggered

    # restoring the remaining set (== full list) clears everything
    LibraryPageMixin._restore_deleted_slugs(host, ["paint", "wordpad"])
    assert suppressed_app_slugs() == set()


# -- checksum-gated re-extraction (periodic icon refresh) ------------------

_H1 = "a" * 64
_H2 = "b" * 64


def _persist_one(root, *, exe_hash):
    from winpodx.core import discovery as d

    app = d.DiscoveredApp(
        name="word",
        full_name="Word",
        executable="C:\\w.exe",
        exe_hash=exe_hash,
        icon_bytes=_APP_PNG,
    )
    d.persist_discovered([app], target_dir=root, add_essentials=False)


def test_persist_skips_unchanged_exe_hash(tmp_path):
    root = tmp_path / "discovered"
    _persist_one(root, exe_hash=_H1)
    sentinel = root / "word" / "SENTINEL"
    sentinel.write_text("x", encoding="utf-8")

    _persist_one(root, exe_hash=_H1)  # same hash -> unchanged -> left as-is
    assert sentinel.exists()  # dir not rmtree'd = re-extraction skipped


def test_persist_reextracts_on_changed_exe_hash(tmp_path):
    root = tmp_path / "discovered"
    _persist_one(root, exe_hash=_H1)
    sentinel = root / "word" / "SENTINEL"
    sentinel.write_text("x", encoding="utf-8")

    _persist_one(root, exe_hash=_H2)  # changed hash -> re-extract
    assert not sentinel.exists()  # dir rmtree'd = rewritten


def test_persist_always_rewrites_when_no_hash(tmp_path):
    root = tmp_path / "discovered"
    _persist_one(root, exe_hash="")  # UWP / hashless -> no gating
    sentinel = root / "word" / "SENTINEL"
    sentinel.write_text("x", encoding="utf-8")

    _persist_one(root, exe_hash="")
    assert not sentinel.exists()  # always rewritten (gate disabled without a hash)


def test_persist_rewrites_unchanged_hash_if_icon_missing(tmp_path):
    root = tmp_path / "discovered"
    _persist_one(root, exe_hash=_H1)
    # Drop the icon: an icon-less entry must rewrite even on an unchanged hash.
    (root / "word" / "icon.png").unlink()
    sentinel = root / "word" / "SENTINEL"
    sentinel.write_text("x", encoding="utf-8")

    _persist_one(root, exe_hash=_H1)
    assert not sentinel.exists()  # rewritten to recover the missing icon


def test_exe_hash_roundtrips_through_toml(tmp_path):
    from winpodx.core.app import load_app
    from winpodx.core.discovery import DiscoveredApp, _render_app_toml

    app = DiscoveredApp(name="word", full_name="Word", executable="C:\\w.exe", exe_hash=_H1)
    d = tmp_path / "word"
    d.mkdir()
    (d / "app.toml").write_text(_render_app_toml(app), encoding="utf-8")
    loaded = load_app(d)
    assert loaded is not None
    assert loaded.exe_hash == _H1


def test_cli_app_routes_every_subcommand(monkeypatch):
    import argparse

    from winpodx.cli import app as cli

    calls = []
    monkeypatch.setattr(cli, "_list_apps", lambda: calls.append(("list",)))
    monkeypatch.setattr(cli, "_refresh_apps", lambda *a: calls.append(("refresh", *a)))
    monkeypatch.setattr(cli, "_run_app", lambda *a, **k: calls.append(("run", *a, k)))
    monkeypatch.setattr(cli, "_install_app", lambda *a: calls.append(("install", *a)))
    monkeypatch.setattr(cli, "_install_all", lambda: calls.append(("install-all",)))
    monkeypatch.setattr(cli, "_remove_app", lambda n: calls.append(("remove", n)))
    monkeypatch.setattr(cli, "_set_hidden", lambda *a: calls.append(("hidden", *a)))
    monkeypatch.setattr(cli, "_show_sessions", lambda: calls.append(("sessions",)))
    monkeypatch.setattr(cli, "_kill_session", lambda n: calls.append(("kill", n)))

    cli.handle_app(argparse.Namespace(app_command="list"))
    cli.handle_app(argparse.Namespace(app_command="refresh", json=True, timeout=9))
    cli.handle_app(
        argparse.Namespace(
            app_command="run", name="word", file="doc.docx", wait=True, extra_args="/safe"
        )
    )
    cli.handle_app(argparse.Namespace(app_command="install", name="word", mime=True))
    cli.handle_app(argparse.Namespace(app_command="install-all"))
    cli.handle_app(argparse.Namespace(app_command="remove", name="word"))
    cli.handle_app(argparse.Namespace(app_command="hide", name="word"))
    cli.handle_app(argparse.Namespace(app_command="show", name="word"))
    cli.handle_app(argparse.Namespace(app_command="sessions"))
    cli.handle_app(argparse.Namespace(app_command="kill", name="word"))

    assert calls == [
        ("list",),
        ("refresh", True, 9),
        ("run", "word", "doc.docx", True, {"extra_args": "/safe"}),
        ("install", "word", True),
        ("install-all",),
        ("remove", "word"),
        ("hidden", "word", True),
        ("hidden", "word", False),
        ("sessions",),
        ("kill", "word"),
    ]


def test_cli_app_unknown_command_and_invalid_name_exit(capsys):
    import argparse

    import pytest

    from winpodx.cli import app as cli

    with pytest.raises(SystemExit) as exc:
        cli.handle_app(argparse.Namespace(app_command="bogus"))
    assert exc.value.code == 1
    assert "Usage: winpodx app" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        cli._remove_app("../bad")
    assert exc.value.code == 1
    assert "Invalid app name" in capsys.readouterr().err


def test_cli_list_apps_prints_rows_and_empty(monkeypatch, capsys):
    from types import SimpleNamespace

    import winpodx.core.app as core_app
    from winpodx.cli import app as cli

    monkeypatch.setattr(core_app, "list_available_apps", lambda: [])
    cli._list_apps()
    assert "No applications found" in capsys.readouterr().out

    apps = [SimpleNamespace(name="word", full_name="Microsoft Word", categories=["Office", "Doc"])]
    monkeypatch.setattr(core_app, "list_available_apps", lambda: apps)
    cli._list_apps()
    output = capsys.readouterr().out
    assert "Full Name" in output
    assert "word" in output
    assert "Office, Doc" in output


def test_cli_refresh_json_streams_progress_and_persists(monkeypatch, capsys):
    import json

    from winpodx.cli import app as cli
    from winpodx.core import config as config_mod
    from winpodx.core import discovery

    found = discovery.DiscoveredApp(
        name="word",
        full_name="Word",
        executable="C:\\Word.exe",
        args="/q",
        source="win32",
        launch_uri="word:",
        wm_class_hint="word",
        icon_path="/tmp/word.png",
    )
    cfg = object()
    persisted = []

    def discover(actual_cfg, *, timeout, progress_callback):
        assert actual_cfg is cfg
        assert timeout == 7
        progress_callback("Registry scanned")
        return [found]

    monkeypatch.setattr(config_mod.Config, "load", staticmethod(lambda: cfg))
    monkeypatch.setattr(discovery, "discover_apps", discover)
    monkeypatch.setattr(discovery, "persist_discovered", lambda apps: persisted.extend(apps))
    monkeypatch.setattr(
        cli, "_register_desktop_entries", lambda apps: persisted.append("registered")
    )

    cli._refresh_apps(True, 7)

    captured = capsys.readouterr()
    assert json.loads(captured.out)[0]["name"] == "word"
    assert "Registry scanned" in captured.err
    assert "OK: discovered 1 app(s)" in captured.err
    assert persisted == [found, "registered"]


def test_cli_refresh_empty_text_output(monkeypatch, capsys):
    from winpodx.cli import app as cli
    from winpodx.core import config as config_mod
    from winpodx.core import discovery

    monkeypatch.setattr(config_mod.Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr(discovery, "discover_apps", lambda *a, **k: [])
    monkeypatch.setattr(discovery, "persist_discovered", lambda apps: None)

    cli._refresh_apps(False, 1)
    assert capsys.readouterr().out == "No apps discovered.\n"


def test_cli_refresh_discovery_errors_have_specific_exit_codes(monkeypatch, capsys):
    import pytest

    from winpodx.cli import app as cli
    from winpodx.core import config as config_mod
    from winpodx.core import discovery

    monkeypatch.setattr(config_mod.Config, "load", staticmethod(lambda: object()))

    for kind, code, expected in (
        ("pod_not_running", 2, "Pod is not running"),
        ("unsupported_backend", 2, "requires podman or docker"),
        ("agent_unavailable", 5, "refresh deferred"),
        ("timeout", 4, "ERROR: boom"),
    ):

        def fail(*args, _kind=kind, **kwargs):
            raise discovery.DiscoveryError("boom", kind=_kind)

        monkeypatch.setattr(discovery, "discover_apps", fail)
        with pytest.raises(SystemExit) as exc:
            cli._refresh_apps(False, 1)
        assert exc.value.code == code
        assert expected in capsys.readouterr().err


def test_cli_run_app_passes_all_metadata_and_waits(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app
    from winpodx.core import provisioner, rdp

    cfg = object()
    waits = []
    pid_file = tmp_path / "word.cproc"
    pid_file.write_text("1", encoding="utf-8")
    session = SimpleNamespace(
        stderr_log=tmp_path / "word.log",
        process=SimpleNamespace(wait=lambda: waits.append(True)),
        pid_file=pid_file,
    )
    info = SimpleNamespace(
        executable="C:\\Word.exe",
        launch_uri="word:",
        wm_class_hint="word",
        args="/q",
        icon_path="/tmp/word.png",
        rdp_overrides={"scale": 140},
        full_name="Word",
    )
    captured = {}
    monkeypatch.setattr(provisioner, "ensure_ready", lambda: cfg)
    monkeypatch.setattr(core_app, "find_app", lambda name: info if name == "word" else None)

    def launch(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return session

    monkeypatch.setattr(rdp, "launch_app", launch)

    cli._run_app("word", "doc.docx", True, extra_args="/safe")

    assert captured["args"] == (cfg, "C:\\Word.exe", "doc.docx")
    assert captured["kwargs"] == {
        "launch_uri": "word:",
        "wm_class_hint": "word",
        "default_args": "/q",
        "extra_args": "/safe",
        "app_icon": "/tmp/word.png",
        "rdp_overrides": {"scale": 140},
    }
    assert waits == [True]
    assert not pid_file.exists()
    assert "Launching Word" in capsys.readouterr().out


def test_cli_run_desktop_waits_and_reports_launch_failure(monkeypatch, tmp_path, capsys):
    import pytest

    from winpodx.cli import app as cli
    from winpodx.core import provisioner, rdp
    from winpodx.desktop import notify

    waits = []
    notices = []
    session = type(
        "Session",
        (),
        {
            "stderr_log": tmp_path / "desktop.log",
            "process": type("Process", (), {"wait": lambda self: waits.append(True)})(),
        },
    )()
    monkeypatch.setattr(provisioner, "ensure_ready", lambda: object())
    monkeypatch.setattr(rdp, "launch_desktop", lambda cfg, extra_args: session)
    monkeypatch.setattr(notify, "notify_error", notices.append)

    cli._run_app("desktop", None, True, extra_args="/size:100%")
    assert waits == [True]
    assert "Launching Windows desktop" in capsys.readouterr().out

    monkeypatch.setattr(
        rdp,
        "launch_desktop",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")),
    )
    with pytest.raises(SystemExit) as exc:
        cli._run_app("desktop", None, False)
    assert exc.value.code == 1
    assert notices == ["x"]
    assert "Launch failed: x" in capsys.readouterr().err


def test_cli_run_app_setup_and_lookup_errors(monkeypatch, capsys):
    import pytest

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app
    from winpodx.core import provisioner
    from winpodx.desktop import notify

    notices = []
    monkeypatch.setattr(notify, "notify_error", notices.append)
    monkeypatch.setattr(
        provisioner, "ensure_ready", lambda: (_ for _ in ()).throw(RuntimeError("not ready"))
    )
    with pytest.raises(SystemExit) as exc:
        cli._run_app("word", None, False)
    assert exc.value.code == 1
    assert notices == ["not ready"]
    assert "Setup error: not ready" in capsys.readouterr().err

    monkeypatch.setattr(provisioner, "ensure_ready", lambda: object())
    monkeypatch.setattr(core_app, "find_app", lambda name: None)
    with pytest.raises(SystemExit) as exc:
        cli._run_app("missing", None, False)
    assert exc.value.code == 1
    assert "Unknown app: missing" in capsys.readouterr().out


def test_cli_install_remove_sessions_and_kill(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app
    from winpodx.core import process
    from winpodx.desktop import entry, icons, mime

    info = SimpleNamespace(
        name="word", full_name="Word", mime_types=["application/docx"], categories=[]
    )
    installed = []
    monkeypatch.setattr(core_app, "find_app", lambda name: info if name == "word" else None)
    monkeypatch.setattr(
        entry, "install_desktop_entry", lambda app: installed.append(app.name) or tmp_path
    )
    monkeypatch.setattr(mime, "register_mime_types", lambda app: installed.append("mime"))
    cli._install_app("word", True)
    assert installed == ["word", "mime"]
    assert "Registered MIME types: application/docx" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        cli._install_app("missing", False)
    assert exc.value.code == 1
    assert "Unknown app: missing" in capsys.readouterr().out

    monkeypatch.setattr(core_app, "list_available_apps", lambda: [info])
    monkeypatch.setattr(icons, "update_icon_cache", lambda: installed.append("cache"))
    cli._install_all()
    assert installed[-2:] == ["word", "cache"]
    assert "1 apps installed" in capsys.readouterr().out

    removed = []
    monkeypatch.setattr(entry, "remove_desktop_entry", removed.append)
    cli._remove_app("word")
    assert removed == ["word"]
    assert "Removed word" in capsys.readouterr().out

    sessions = [SimpleNamespace(app_name="word", pid=42, is_alive=True)]
    monkeypatch.setattr(process, "list_active_sessions", lambda: sessions)
    cli._show_sessions()
    assert "word" in capsys.readouterr().out
    monkeypatch.setattr(process, "list_active_sessions", lambda: [])
    cli._show_sessions()
    assert "No active sessions" in capsys.readouterr().out

    monkeypatch.setattr(process, "kill_session", lambda name: name == "word")
    cli._kill_session("word")
    with pytest.raises(SystemExit) as exc:
        cli._kill_session("excel")
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Killed session: word" in captured.out
    assert "No active session found: excel" in captured.err


@pytest.mark.parametrize(
    ("executable", "launch_uri", "wm_class_hint", "tracking_id"),
    [
        (r"C:\Program Files\Microsoft Office\WINWORD.EXE", "", "office", "winword"),
        ("explorer.exe", "Microsoft.WindowsCalculator_123!App", " Calc.App ", "calc.app"),
        (
            "explorer.exe",
            "Microsoft.WindowsCalculator_123!App",
            "not a valid hint",
            "winpodx-uwp-microsoft-windowscalculator_123-app",
        ),
        (r"C:\Program Files\Acme\Acme Editor.exe", "", "", "acme editor"),
    ],
)
def test_cli_kill_accepts_app_slug_and_raw_tracking_id(
    monkeypatch, executable, launch_uri, wm_class_hint, tracking_id
):
    from unittest.mock import Mock

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app
    from winpodx.core import process

    app = core_app.AppInfo(
        "alias", "App", executable, launch_uri=launch_uri, wm_class_hint=wm_class_hint
    )
    find_app = Mock(return_value=app)
    kill_session = Mock(side_effect=lambda name: name == tracking_id)
    monkeypatch.setattr(core_app, "find_app", find_app)
    monkeypatch.setattr(process, "kill_session", kill_session)

    cli._kill_session("alias")
    assert [call.args for call in kill_session.call_args_list] == [("alias",), (tracking_id,)]
    find_app.assert_called_once_with("alias")
    find_app.reset_mock()
    kill_session.reset_mock()

    cli._kill_session(tracking_id)
    kill_session.assert_called_once_with(tracking_id)
    find_app.assert_not_called()


def test_cli_kill_resolves_slug_too_long_to_be_a_tracking_filename(monkeypatch, tmp_path, capsys):
    import signal
    from unittest.mock import Mock

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app
    from winpodx.core import process

    slug = "a" * 255
    app = core_app.AppInfo(slug, "Word", r"C:\Office\WINWORD.EXE")
    find_app = Mock(return_value=app)
    kill_group = Mock()
    marker = tmp_path / "winword.cproc"
    marker.write_text("4242")
    monkeypatch.setattr(core_app, "find_app", find_app)
    monkeypatch.setattr(process, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(process, "_pid_alive", Mock(side_effect=[True, False]))
    monkeypatch.setattr(process, "is_freerdp_pid", lambda _pid: True)
    monkeypatch.setattr(process.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(process.os, "killpg", kill_group)
    monkeypatch.setattr(process.time, "sleep", Mock())

    cli._kill_session(slug)

    find_app.assert_called_once_with(slug)
    kill_group.assert_called_once_with(4242, signal.SIGTERM)
    assert not marker.exists()
    assert f"Killed session: {slug}" in capsys.readouterr().out


def test_cli_register_entries_installs_prunes_and_warns(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app
    from winpodx.desktop import entry, icons
    from winpodx.utils import paths

    apps_dir = tmp_path / "applications"
    apps_dir.mkdir()
    for name in ("winpodx-stale.desktop", "winpodx-gui.desktop", "winpodx-word.desktop"):
        (apps_dir / name).write_text("x", encoding="utf-8")
    word = SimpleNamespace(name="word", full_name="Word")
    installed = []
    removed = []
    monkeypatch.setattr(core_app, "list_available_apps", lambda: [word])
    monkeypatch.setattr(entry, "install_desktop_entry", lambda app: installed.append(app.name))
    monkeypatch.setattr(entry, "install_desktop_shortcut", lambda: installed.append("desktop"))
    monkeypatch.setattr(entry, "remove_desktop_entry", removed.append)
    monkeypatch.setattr(icons, "update_icon_cache", lambda: installed.append("cache"))
    monkeypatch.setattr(paths, "applications_dir", lambda: apps_dir)

    cli._register_desktop_entries(
        [SimpleNamespace(slug="word", name="word"), SimpleNamespace(slug="unknown", name="unknown")]
    )

    assert installed == ["word", "desktop", "cache"]
    assert removed == ["stale"]
    error = capsys.readouterr().err
    assert "Registered 1 app(s)" in error
    assert "unknown" in error
    assert "Removed 1 stale desktop entry" in error


def test_cli_register_entries_lists_registered_names_sorted(monkeypatch, tmp_path, capsys):
    # #530: the install flow prints WHICH apps landed, sorted so a multi-app
    # registration is stable across runs; a regression to set order would reorder it.
    from types import SimpleNamespace

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app
    from winpodx.desktop import entry, icons
    from winpodx.utils import paths

    apps_dir = tmp_path / "applications"
    apps_dir.mkdir()
    word = SimpleNamespace(name="word", full_name="Word")
    acrobat = SimpleNamespace(name="acrobat", full_name="Acrobat")
    monkeypatch.setattr(core_app, "list_available_apps", lambda: [word, acrobat])
    monkeypatch.setattr(entry, "install_desktop_entry", lambda app: None)
    monkeypatch.setattr(entry, "install_desktop_shortcut", lambda: None)
    monkeypatch.setattr(entry, "remove_desktop_entry", lambda slug: None)
    monkeypatch.setattr(icons, "update_icon_cache", lambda: None)
    monkeypatch.setattr(paths, "applications_dir", lambda: apps_dir)

    cli._register_desktop_entries(
        [SimpleNamespace(slug="word", name="word"), SimpleNamespace(slug="acrobat", name="acrobat")]
    )

    error = capsys.readouterr().err
    acrobat_at = error.index("Acrobat")
    word_at = error.index("Word")
    assert acrobat_at < word_at, "registered names must print in sorted order"


def test_cli_set_hidden_not_found_and_success(monkeypatch, capsys):
    from types import SimpleNamespace

    import pytest

    from winpodx.cli import app as cli
    from winpodx.core import app as core_app

    monkeypatch.setattr(core_app, "set_app_hidden", lambda name, hidden: None)
    with pytest.raises(SystemExit) as exc:
        cli._set_hidden("word", True)
    assert exc.value.code == 1
    assert "not found" in capsys.readouterr().err

    monkeypatch.setattr(
        core_app,
        "set_app_hidden",
        lambda name, hidden: SimpleNamespace(name=name, full_name=name, hidden=hidden),
    )
    cli._set_hidden("word", True)
    cli._set_hidden("word", False)
    output = capsys.readouterr().out
    assert "Hid 'word'" in output
    assert "Showing 'word'" in output
