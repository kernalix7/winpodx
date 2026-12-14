# SPDX-License-Identifier: MIT
"""Freedesktop .desktop entry file generation and management."""

from __future__ import annotations

import logging
import os
import shutil
import struct
import sys
import tempfile
from pathlib import Path

from winpodx.core.app import AppInfo
from winpodx.core.i18n import tr
from winpodx.desktop._svg_export import _export_png_svg
from winpodx.desktop.icons import _install_user_file
from winpodx.desktop.menu import (
    FOLDER_KEY,
    category_for_folder,
    install_menu_folder,
    remove_menu_folder,
)
from winpodx.utils.paths import applications_dir, icons_dir

log = logging.getLogger(__name__)

DESKTOP_TEMPLATE = """\
[Desktop Entry]
Version=1.0
Type=Application
Name={full_name}
Comment={comment}
Exec={winpodx_exe} app run {name} %u
Icon={icon_name}
Categories={categories}
MimeType={mime_types}
Keywords=windows;winpodx;rdp;{name};
Terminal=false
StartupNotify=true
StartupWMClass={wm_class}
{folder_line}Actions=WindowsDesktop;

[Desktop Action WindowsDesktop]
Name={desktop_action_name}
Exec={winpodx_exe} app run desktop
"""

# Default Comment when discovery couldn't pull a real description from
# the app's metadata. Better than nothing — keeps the .desktop spec's
# Comment field non-empty for menu tooltips and file managers.
_DEFAULT_COMMENT = "Windows application via WinPodX"

# #769: reserved filename stem for the "full Windows desktop" launcher
# shortcut (equivalent to `winpodx app run desktop`). It lives alongside the
# per-app winpodx-<slug>.desktop entries (same "winpodx-" prefix, same menu
# folder) so it shows up in the same DE menu group -- but it is NOT an app
# entry, and slug is never a discovered AppInfo.name. Callers that prune
# stale winpodx-*.desktop files by slug (cli/app.py, gui/workers.py) must
# skip this stem explicitly.
DESKTOP_SHORTCUT_STEM = "winpodx-full-desktop"

_DESKTOP_SHORTCUT_TEMPLATE = """\
[Desktop Entry]
Version=1.0
Type=Application
Name=Windows Desktop
Comment=Full Windows desktop session via WinPodX
Exec={winpodx_exe} app run desktop
Icon=winpodx
Categories={categories}
Keywords=windows;winpodx;rdp;desktop;
Terminal=false
StartupNotify=true
"""


def _write_user_desktop(path: Path, content: str) -> None:
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        tmp.chmod(0o644)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def update_desktop_database() -> None:
    """Rebuild the applications ``mimeinfo.cache`` so ``MimeType=`` lines take
    effect — without it, an app's declared file associations never surface in
    the file manager's "Open with" menu (#545). Best-effort: no-op when
    ``update-desktop-database`` isn't installed; never raises.
    """
    import subprocess

    tool = shutil.which("update-desktop-database")
    if not tool:
        return
    try:
        subprocess.run(
            [tool, str(applications_dir())],
            check=False,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        log.debug("update-desktop-database failed", exc_info=True)


def _winpodx_exe() -> str:
    """Return the absolute path to the winpodx executable.

    Desktop entries must use an absolute path so they work when launched by
    desktop environments that run apps as systemd transient units with a
    stripped PATH (e.g. Deepin's dde-application-manager, KDE on Fedora
    Kinoite).  A bare ``winpodx`` there fails with "Could not find the program
    'winpodx'" (#779).

    ``shutil.which`` only sees the PATH of whatever process writes the entry,
    and that is not always the user's interactive PATH: ``install.sh`` runs
    provisioning through the absolute ``~/.local/bin/winpodx`` symlink, so a
    shell that has not picked up ``~/.local/bin`` yet resolves nothing.  Fall
    back through the locations we actually install launchers to before giving
    up on the bare name (still the last resort, e.g. during tests).
    """
    # Inside an AppImage the console script lives on an ephemeral mount
    # (/tmp/.mount_*) that disappears when the process exits, so writing it
    # into Exec= yields entries that break on the next boot. $APPIMAGE is the
    # stable path to the image itself and forwards argv to the entrypoint.
    appimage = os.environ.get("APPIMAGE", "")
    if appimage and _is_executable_file(Path(appimage)):
        return appimage

    found = shutil.which("winpodx")
    if found:
        return found

    for candidate in (
        # Same prefix as the running interpreter — a pip/venv install puts the
        # console script next to python (covers `python -m winpodx` in a venv).
        Path(sys.executable).parent / "winpodx",
        # The symlink install.sh creates; the usual answer on #779 hosts.
        Path.home() / ".local" / "bin" / "winpodx",
        # Distro / system-wide installs (RPM, DEB, AUR).
        Path("/usr/local/bin/winpodx"),
        Path("/usr/bin/winpodx"),
    ):
        if _is_executable_file(candidate):
            return str(candidate)

    return "winpodx"


def _winpodx_exec_prefix() -> str:
    """Encode the command prefix for launching WinPodX from a desktop entry."""
    program = _winpodx_exe()
    # GIO checks the executable exists before expanding field codes. Make the
    # percent-bearing path an argument to a fixed script, never shell source.
    prefix = r'/bin/sh -c "exec \\"\\$@\\"" winpodx ' if "%" in program else ""
    program = program.replace("%", "%%")
    if not any(char in program for char in " \t\n\r\"'\\><~|&;$*?#()`"):
        return prefix + program
    # Desktop-entry string escapes are decoded before Exec argument quoting.
    program = (
        program.replace("\\", r"\\\\")
        .replace('"', r'\\"')
        .replace("$", r"\\$")
        .replace("`", r"\\`")
        .replace("\t", r"\t")
        .replace("\n", r"\n")
        .replace("\r", r"\r")
    )
    return f'{prefix}"{program}"'


def _is_executable_file(path: Path) -> bool:
    """True when ``path`` is an existing file we are allowed to execute."""
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def install_desktop_entry(app: AppInfo) -> Path:
    """Create and install a .desktop file for a Windows app."""
    dest_dir = applications_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    icon_name = _install_icon(app)

    # StartupWMClass must be byte-identical to the /wm-class token FreeRDP is
    # given (rdp.py), or the WM can't match the RemoteApp window to this entry
    # -- shared resolver handles UWP (AUMID slug) + wm_class_hint, not just the
    # exe stem (a UWP exe stem like "microsoft" never matched, so Calculator &
    # other UWP apps showed up unmatched in the taskbar).
    from winpodx.core.rdp import resolve_wm_class

    wm_class = resolve_wm_class(
        app.executable,
        getattr(app, "wm_class_hint", None) or None,
        getattr(app, "launch_uri", None) or None,
    )

    # Prefer the app's real description (from exe metadata / .lnk Comment /
    # UWP <Description>); fall back to the generic stamp when blank. Strip
    # newlines and tabs because the .desktop spec keys are line-terminated
    # and a newline mid-Comment would corrupt later keys.
    comment = (app.description or "").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    comment = comment.strip() or _DEFAULT_COMMENT

    # Same line-termination hazard for the Name= key: full_name comes from guest
    # discovery JSON (a compromised/hostile guest could embed a newline to inject
    # arbitrary .desktop keys like Exec= into the launcher spec). Strip control
    # whitespace exactly as Comment= does, and fall back to the slug if blank.
    full_name = (app.full_name or app.name).replace("\n", " ").replace("\r", " ").replace("\t", " ")
    full_name = full_name.strip() or app.name

    # Consolidate every Windows app under the "winpodx" menu folder (Wine-style)
    # instead of scattering them across native categories. #581 Goal 2: the entry
    # carries the LEAF category for its Start Menu subfolder (just X-winpodx for a
    # top-level app, or X-winpodx-<slug-chain> for a foldered one), so it lands in
    # exactly one nested sub-group that the winpodx .menu fragment defines.
    # App-type discoverability stays via Keywords for menu search.
    folder = (getattr(app, "start_menu_folder", "") or "").strip()
    categories = f"{category_for_folder(folder)};"
    # Record the display folder path so menu.py can rebuild the nested tree +
    # name each .directory. Sanitised upstream; strip stray newlines defensively.
    folder_line = ""
    if folder:
        safe_folder = folder.replace("\n", " ").replace("\r", " ").strip()
        folder_line = f"{FOLDER_KEY}={safe_folder}\n"

    # #421/#694: register the app for its URL schemes too, as
    # x-scheme-handler/<scheme> MIME entries alongside its file MIME types. The
    # schemes were already policy-filtered in discovery, so no re-escaping here.
    mime_entries = list(app.mime_types) + [
        f"x-scheme-handler/{s}" for s in (getattr(app, "url_schemes", None) or [])
    ]

    content = DESKTOP_TEMPLATE.format(
        winpodx_exe=_winpodx_exec_prefix(),
        full_name=full_name,
        name=app.name,
        comment=comment,
        icon_name=icon_name,
        categories=categories,
        mime_types=";".join(mime_entries) + ";" if mime_entries else "",
        wm_class=wm_class,
        folder_line=folder_line,
        desktop_action_name=tr("Windows Desktop"),
    )

    desktop_path = dest_dir / f"winpodx-{app.name}.desktop"
    # Explicit UTF-8: .desktop spec requires UTF-8; system locale may be C/POSIX.
    _write_user_desktop(desktop_path, content)

    # Ensure the folder definition exists so the category resolves to a named
    # submenu rather than "Lost & Found". Idempotent + best-effort: a failure
    # here must not block the (already written) entry.
    try:
        install_menu_folder()
    except OSError as e:
        log.warning("Could not write winpodx menu folder definition: %s", e)

    # Register file + URL-scheme associations so the app shows up in "Open with"
    # (#545) and as a URL handler (#421/#694). Only when it declares something --
    # most apps don't, so the cache rebuild stays bounded to the few that need it.
    if mime_entries:
        update_desktop_database()

    return desktop_path


def install_desktop_shortcut() -> Path:
    """Create and install the "Windows Desktop" launcher .desktop file (#769).

    Equivalent to ``winpodx app run desktop`` -- opens the full Windows
    desktop (no RemoteApp), so users don't need a terminal for it. Lands
    under the same winpodx menu folder as the per-app entries, reusing the
    shared winpodx icon (no per-entry icon to install/clean up).
    """
    dest_dir = applications_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)

    content = _DESKTOP_SHORTCUT_TEMPLATE.format(
        winpodx_exe=_winpodx_exec_prefix(),
        categories=f"{category_for_folder('')};",
    )

    desktop_path = dest_dir / f"{DESKTOP_SHORTCUT_STEM}.desktop"
    _write_user_desktop(desktop_path, content)

    # Same best-effort folder bootstrap as install_desktop_entry: guarantees
    # the winpodx menu category resolves even if this is the very first
    # winpodx entry ever installed (e.g. before any app has been discovered).
    try:
        install_menu_folder()
    except OSError as e:
        log.warning("Could not write winpodx menu folder definition: %s", e)

    return desktop_path


def remove_desktop_shortcut() -> None:
    """Remove the "Windows Desktop" launcher .desktop file (#769).

    No per-entry icon to clean up -- it uses the shared winpodx icon. Mirrors
    remove_desktop_entry's rebuild-or-tear-down of the menu folder so an
    emptied folder is still pruned correctly.
    """
    apps_dir = applications_dir()
    (apps_dir / f"{DESKTOP_SHORTCUT_STEM}.desktop").unlink(missing_ok=True)

    try:
        if apps_dir.exists() and any(apps_dir.glob("winpodx-*.desktop")):
            install_menu_folder()
        else:
            remove_menu_folder()
    except OSError as e:  # pragma: no cover - defensive, never blocks removal
        log.warning("Could not update winpodx menu folder definition: %s", e)


def remove_desktop_entry(app_name: str) -> None:
    """Remove the .desktop file, icons, and MIME associations for a Windows app."""
    # MIME cleanup must precede file deletion; unregister only reads app.name.
    try:
        from winpodx.core.app import AppInfo
        from winpodx.desktop.mime import unregister_mime_types

        unregister_mime_types(AppInfo(name=app_name, full_name=app_name, executable=""))
    except Exception as e:  # pragma: no cover - defensive, never blocks removal
        log.warning("MIME unregister failed for %s: %s", app_name, e)

    apps_dir = applications_dir()
    desktop_path = apps_dir / f"winpodx-{app_name}.desktop"
    desktop_path.unlink(missing_ok=True)

    from winpodx.desktop.mime_icons import remove_mime_icons

    remove_mime_icons(app_name)

    # Clean both scalable/apps (SVG) and sized dirs (PNG fallbacks from old installs).
    hicolor = icons_dir()
    scalable_apps = hicolor / "scalable" / "apps"
    for ext in (".svg", ".png"):
        (scalable_apps / f"winpodx-{app_name}{ext}").unlink(missing_ok=True)

    for size_dir in hicolor.glob("*x*/apps"):
        (size_dir / f"winpodx-{app_name}.svg").unlink(missing_ok=True)
        (size_dir / f"winpodx-{app_name}.png").unlink(missing_ok=True)

    # Keep the nested menu tree consistent. The GUI launcher's entry is
    # winpodx.desktop (no "winpodx-" prefix), so it never counts here.
    #   - last app gone -> tear the whole folder down (no empty "winpodx").
    #   - apps remain   -> rebuild so an emptied subfolder's .directory is
    #     pruned and the .menu fragment drops the now-unused node (#581 Goal 2).
    try:
        if apps_dir.exists() and any(apps_dir.glob("winpodx-*.desktop")):
            install_menu_folder()
        else:
            remove_menu_folder()
    except OSError as e:  # pragma: no cover - defensive, never blocks removal
        log.warning("Could not update winpodx menu folder definition: %s", e)


# hicolor's fixed-size directories. A PNG goes in the one closest to its real
# dimensions: the directory name is a declaration about the file, so putting an
# 88x88 UWP logo in 32x32/apps means anything asking the theme for a 32px icon
# is handed something nearly three times that (#702).
_HICOLOR_SIZES = (16, 22, 24, 32, 48, 64, 128, 256)
_DEFAULT_PNG_SIZE = 32


def _png_dimensions(path: Path) -> tuple[int, int] | None:
    """Read a PNG's pixel dimensions from its IHDR, or None if unreadable.

    Parsed by hand rather than through an image library: winpodx is stdlib-only
    on 3.11+, and the first 24 bytes are all this needs.
    """
    try:
        with path.open("rb") as fh:
            header = fh.read(24)
    except OSError:
        return None
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    try:
        width, height = struct.unpack(">II", header[16:24])
    except struct.error:
        return None
    if not (0 < width <= 1 << 16) or not (0 < height <= 1 << 16):
        return None
    return width, height


def _hicolor_bucket(path: Path) -> int:
    """Pick the hicolor size directory a PNG belongs in.

    Uses the larger edge, so a non-square icon is not filed under a size it
    overflows. Falls back to 32 when the file is not a readable PNG — the same
    directory everything used to land in, so a malformed file behaves as before
    rather than disappearing somewhere unexpected.
    """
    dims = _png_dimensions(path)
    if dims is None:
        return _DEFAULT_PNG_SIZE
    largest = max(dims)
    return min(_HICOLOR_SIZES, key=lambda size: (abs(size - largest), size))


def _remove_stale_icon_copies(icon_name: str, *, keep: Path) -> None:
    """Delete this icon from every sized hicolor directory except ``keep``."""
    for size_dir in icons_dir().glob("*x*/apps"):
        stale = size_dir / f"{icon_name}.png"
        if stale == keep:
            continue
        try:
            stale.unlink(missing_ok=True)
        except OSError as e:  # pragma: no cover - a stale copy is not worth failing over
            log.debug("could not remove stale icon %s: %s", stale, e)


def _install_icon(app: AppInfo) -> str:
    """Install app icon into the hicolor icon theme. Returns the icon name.

    SVG icons go to scalable/apps/; a PNG keeps its sized fallback and, when
    suitable, gains a lossless raster SVG wrapper. Other formats use winpodx.
    """
    icon_name = f"winpodx-{app.name}"

    if not app.icon_path:
        return "winpodx"

    src = Path(app.icon_path)
    # Refuse symlinks: prevents a stray/malicious link from leaking targets via copy.
    if src.is_symlink() or not src.exists():
        return "winpodx"

    suffix = src.suffix.lower()
    if suffix == ".svg":
        dest_dir = icons_dir() / "scalable" / "apps"
        dest = dest_dir / f"{icon_name}.svg"
    elif suffix == ".png":
        # Discovered apps often only have PNG from extracted Windows resources,
        # and those come at whatever size the resource happened to be — UWP
        # logos are commonly 44x44 or 88x88, not 32x32.
        bucket = _hicolor_bucket(src)
        dest_dir = icons_dir() / f"{bucket}x{bucket}" / "apps"
        dest = dest_dir / f"{icon_name}.png"
        # An upgrade can move an icon between buckets (everything used to land
        # in 32x32). Drop the old copies first, or the theme keeps serving a
        # stale one from whichever directory it searches first.
        _remove_stale_icon_copies(icon_name, keep=dest)
    else:
        log.warning(
            "Icon %s for app %s is not SVG or PNG (%s); "
            "hicolor accepts only those. Falling back to default winpodx icon.",
            src,
            app.name,
            src.suffix,
        )
        return "winpodx"

    dest_dir.mkdir(parents=True, exist_ok=True)
    _install_user_file(src, dest)

    if suffix == ".png":
        try:
            _export_png_svg(dest, icons_dir() / "scalable" / "apps" / f"{icon_name}.svg")
        except OSError as e:
            log.debug("Could not export desktop SVG for %s; keeping PNG fallback: %s", icon_name, e)

    return icon_name
