# SPDX-License-Identifier: MIT
"""FreeRDP session management."""

from __future__ import annotations

import base64
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from winpodx.core.config import Config
from winpodx.core.i18n import tr
from winpodx.core.url_schemes import sanitize_url_arg, url_scheme_of
from winpodx.display.detector import session_type
from winpodx.display.x11 import resolve_x11_environment
from winpodx.utils.paths import runtime_dir

log = logging.getLogger(__name__)

# Characters invalid in Windows file paths; rejected by linux_to_unc.
_INVALID_WIN_CHARS: frozenset[str] = frozenset('*?"<>|')

# UWP AUMID: <PackageFamilyName>!<AppId>
#   PackageFamilyName := <Name>_<PublisherId>  (Name dotted, PublisherId is
#   a 13-char hash; Microsoft docs don't fix its alphabet but all observed
#   values are [a-z0-9])
#   AppId := up to 64 chars of word / dot / hyphen.
# Kept strict to block values with separators FreeRDP parses (``,``) or
# shell metacharacters a malicious discovery JSON could smuggle in.
_AUMID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}![A-Za-z0-9._-]{1,64}$")

# /wm-class and the /app name: sub-key must be a bounded, shell-safe token;
# we lowercase first so the regex only needs to cover the trimmed form.
_WM_CLASS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _is_valid_aumid(value: str) -> bool:
    """Return True if ``value`` is a syntactically valid UWP AUMID."""
    return _AUMID_RE.fullmatch(value) is not None


def _is_safe_wm_class(value: str) -> bool:
    """Return True if ``value`` is a safe /wm-class / name: token."""
    return _WM_CLASS_RE.fullmatch(value) is not None


def _uwp_fallback_wm_class(aumid: str) -> str:
    """Derive a unique wm-class from a validated AUMID.

    Used when ``wm_class_hint`` is missing or fails ``_is_safe_wm_class``.
    A single ``winpodx-uwp`` bucket would collide pid files and make
    the Linux WM group unrelated UWP apps as one taskbar entry, so we
    slug the AUMID (already ``_is_valid_aumid``-validated) to produce
    ``winpodx-uwp-<slug>`` — unique per app, still bounded and shell-safe.
    """
    # AUMID is already validated to [A-Za-z0-9._-]+!..., so lowercasing
    # and replacing '!'/'.' with '-' keeps it inside the _WM_CLASS_RE alphabet.
    slug = aumid.lower().replace("!", "-").replace(".", "-")
    # Collapse any run of dashes introduced by the substitution.
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-_")
    candidate = f"winpodx-uwp-{slug}" if slug else "winpodx-uwp"
    # /wm-class tokens are bounded at 64 chars by _WM_CLASS_RE; truncate
    # rather than fail because the AUMID itself is legitimately long.
    if len(candidate) > 64:
        candidate = candidate[:64].rstrip("-_")
    if not _is_safe_wm_class(candidate):
        return "winpodx-uwp"
    return candidate


def resolve_wm_class(
    app_executable: str | None,
    wm_class_hint: str | None = None,
    launch_uri: str | None = None,
) -> str:
    """The ``/wm-class`` token FreeRDP is given for this app.

    SINGLE SOURCE OF TRUTH: the app's ``.desktop`` ``StartupWMClass`` must be
    byte-identical to this, or the Linux WM can't line the RemoteApp window up
    under the launcher icon and the app shows up as an unmatched window (no
    taskbar grouping / icon). UWP apps (``launch_uri`` is an AUMID) have no real
    exe path, so the exe-stem default yields a useless token (e.g. ``microsoft``
    from ``Microsoft.WindowsCalculator_...!App``); they fall back to a slug of
    the AUMID instead. Mirrors the resolution in ``build_rdp_command`` exactly.
    """
    from pathlib import PureWindowsPath

    hint = (wm_class_hint or "").strip().lower()
    if launch_uri:
        aumid = launch_uri.strip()
        if _is_valid_aumid(aumid):
            if hint and _is_safe_wm_class(hint):
                return hint
            return _uwp_fallback_wm_class(aumid)
    stem = PureWindowsPath(app_executable or "").stem.lower()
    name_token = hint or stem
    if not _is_safe_wm_class(name_token):
        name_token = stem
    return name_token


@dataclass
class RDPSession:
    app_name: str
    process: subprocess.Popen | None = None

    @property
    def pid_file(self) -> Path:
        return runtime_dir() / f"{self.app_name}.cproc"

    @property
    def stderr_log(self) -> Path:
        return runtime_dir() / f"{self.app_name}.stderr"

    @property
    def stderr_tail(self) -> bytes:
        try:
            data = self.stderr_log.read_bytes()
        except OSError:
            return b""
        return data[-2048:]

    @property
    def is_running(self) -> bool:
        if self.process is None:
            return False
        return self.process.poll() is None


def _find_media_base() -> Path | None:
    """Find a live removable-media parent dir to expose as ``\\tsclient\\media``.

    Returns the *deepest existing* media-parent so a USB plugged in **after**
    the FreeRDP session starts still shows up on a refresh: FreeRDP's drive
    redirection passes the host directory through live (each guest enumeration
    re-reads the host fs), and xfreerdp runs in the host mount namespace (no
    ``unshare`` since #214), so a submount appearing under the redirected dir
    propagates and a guest Explorer refresh (F5) reveals it.

    The per-user dirs (``/run/media/$USER``, ``/media/$USER``) are preferred so
    the shortcut lands one level above the volume (``\\media\\<LABEL>``). They
    only exist once udisks has mounted something for this user, so we also
    accept the persistent parents (``/run/media``, ``/media``) — that catches
    the case where nothing is mounted *yet* at launch but a USB is inserted
    later (it then appears at ``\\media\\$USER\\<LABEL>`` on refresh). Returns
    None only when no media subsystem dir exists at all.
    """
    user = os.environ.get("USER", "")

    for base in (
        Path("/run/media") / user,
        Path("/media") / user,
        Path("/run/media"),
        Path("/media"),
    ):
        if base.is_dir():
            return base

    return None


def _media_redirect_base() -> Path:
    """Directory to expose as ``\\tsclient\\media`` (the guest's USB shortcut).

    install.bat always drops a ``USB`` desktop shortcut pointing at
    ``\\tsclient\\media``. If we only redirected the drive when removable
    media is mounted, clicking that shortcut with no USB plugged in failed
    with "``\\tsclient\\media`` is not accessible ... invalid address". So
    always redirect *something*: a live media parent when one exists (see
    ``_find_media_base`` — chosen so a late-inserted USB shows on refresh),
    otherwise an empty placeholder dir so the shortcut opens to an empty
    folder instead of erroring.
    """
    from winpodx.utils.paths import data_dir

    base = _find_media_base()
    if base is not None:
        return base
    placeholder = data_dir() / "media"
    try:
        placeholder.mkdir(parents=True, exist_ok=True)
    except OSError as e:  # noqa: BLE001
        log.debug("could not create media placeholder %s: %s", placeholder, e)
    return placeholder


# Success-only cache, keyed by preference; a miss is not cached so a
# mid-session install is picked up.
_FREERDP_CACHE: dict[str, tuple[str, str]] = {}
# Sentinel distinguishes "not probed yet" from "probed, no version found":
# a failed probe must not re-run --version on every call.
_UNPROBED = object()
_FREERDP_VERSION_CACHE: object = _UNPROBED

# FreeRDP 3.5.x and earlier have RAIL window-ordering bugs that leave a
# RemoteApp connected with its window never mapped, or painted with the stale
# logon framebuffer (#546, #332, #733, #785). Advisory only: the same binary
# drives full-desktop sessions and plenty of apps fine.
FREERDP_RAIL_FLOOR = (3, 6, 0)
_SDL_WAYLAND_RAIL_FLOOR = (3, 33, 1)
_SDL_CLIENT_NAMES = ("sdl3-freerdp", "sdl-freerdp3", "sdl-freerdp")


def _freerdp_version_command(found: tuple[str, str]) -> list[str]:
    path, kind = found
    return (shlex.split(path) if kind == "flatpak" else [path]) + ["--version"]


def _probe_freerdp_version(
    found: tuple[str, str], *, env: Mapping[str, str] | None = None
) -> tuple[int, int, int] | None:
    cmd = _freerdp_version_command(found)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=5, check=False, env=env
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None

    return _parse_freerdp_version((result.stdout or "") + (result.stderr or ""))


def _parse_freerdp_version(output: str) -> tuple[int, int, int] | None:
    # /buildconfig can include the frontend name before the version.
    match = re.search(r"FreeRDP version(?: \[[^\]]+\])?\s+(\d+)\.(\d+)(?:\.(\d+))?", output)
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3] or "0")


def freerdp_version() -> tuple[int, int, int] | None:
    """Return the installed FreeRDP version, or ``None`` if undetectable.

    The result is cached for the whole process and shared by the launcher and
    ``doctor``. The launcher path must know the major version to pick the right
    ``/app:`` syntax, and doctor reports the full triple. ``find_freerdp`` can
    return a whole ``flatpak run … com.freerdp.FreeRDP`` command line, so the
    shared probe splits launchers before appending ``--version``.
    """
    global _FREERDP_VERSION_CACHE
    if _FREERDP_VERSION_CACHE is not _UNPROBED:
        return _FREERDP_VERSION_CACHE  # type: ignore[return-value]

    found = find_freerdp()
    _FREERDP_VERSION_CACHE = None if found is None else _probe_freerdp_version(found)
    return _FREERDP_VERSION_CACHE  # type: ignore[return-value]


def freerdp_rail_warning() -> str | None:
    """Human-readable warning when the installed FreeRDP predates working RAIL.

    ``None`` when the version is fine, undetectable, or not FreeRDP 3 — an
    unknown version must not produce a scary message on a working setup.
    """
    ver = freerdp_version()
    if ver is None or ver[0] != 3 or ver >= FREERDP_RAIL_FLOOR:
        return None
    shown = ".".join(str(p) for p in ver)
    floor = ".".join(str(p) for p in FREERDP_RAIL_FLOOR)
    return (
        f"FreeRDP {shown} is older than {floor} and has known RemoteApp window bugs: "
        "the app may connect without ever showing a window, or show one still painted "
        "with the Windows logon screen. Upgrading FreeRDP (newer distro package, or the "
        "winpodx AppImage, which bundles its own) is the fix."
    )


def freerdp_major_version() -> int:
    """Return the FreeRDP major version (2 or 3), or 3 on detection failure.

    Thin wrapper over :func:`freerdp_version` (one shared probe). Defaults to 3 when
    the version probe can't run cleanly because: (a) winpodx targets
    FreeRDP 3+ anyway, (b) the combined ``/app:program:X,name:Y,cmd:Z``
    syntax is FreeRDP 3-only and is what most users hit, (c) on
    FreeRDP 2 hosts the user gets the (now-rare) Microsoft Store
    fallback symptom rather than a silent crash.

    The branching matters because FreeRDP 3 made ``/app:`` parse its
    value as ``<key>:<value>,...`` rather than as a bare path, so
    ``/app:C:\\Path\\app.exe`` (FreeRDP 2 syntax) is rejected with
    ``Unexpected keyword`` at the ``C:`` prefix. The combined form is
    the only ``/app:`` form FreeRDP 3 accepts. Conversely, FreeRDP 2
    parses the entire combined string as a literal path and lands on
    the Store fallback (#158).
    """
    ver = freerdp_version()
    # 3 is the safest default: winpodx targets FreeRDP 3+, and the combined
    # ``/app:`` syntax the launcher builds is FreeRDP-3-only.
    return ver[0] if ver is not None else 3


def _find_native_freerdp() -> tuple[str, str] | None:
    """First available native FreeRDP binary, with the legacy X11 preference."""
    probes = ((("xfreerdp3", "xfreerdp"), "xfreerdp"), (_SDL_CLIENT_NAMES, "sdl"))
    for names, kind in probes:
        for name in names:
            path = shutil.which(name)
            if path:
                return (path, kind)
    return None


@lru_cache(maxsize=8)
def _sdl_wayland_has_rail(binary: str, socket: str) -> bool:
    # SDL initializes video for /buildconfig, so this also checks that the
    # binary can open the Wayland display without XWayland.
    try:
        result = subprocess.run(
            [binary, "/buildconfig"],
            env={**os.environ, "SDL_VIDEODRIVER": "wayland", "WAYLAND_DISPLAY": socket},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode:
        return False
    output = result.stdout + result.stderr
    version = _parse_freerdp_version(output)
    options = output.split()
    return (
        version is not None
        and version >= _SDL_WAYLAND_RAIL_FLOOR
        and "WITH_CLIENT_SDL3=ON" in options
        and "WITH_WAYLAND=ON" in options
        # Don't mistake a non-versioned SDL2 binary for SDL3 in a dual build.
        and (Path(binary).name == "sdl3-freerdp" or "WITH_CLIENT_SDL2=ON" not in options)
    )


def _find_wayland_sdl() -> tuple[str, str] | None:
    if session_type() != "wayland" or os.environ.get("SDL_VIDEODRIVER", "") not in ("", "wayland"):
        return None
    display = os.environ.get("WAYLAND_DISPLAY")
    if not display:
        return None
    socket = Path(display)
    if not socket.is_absolute():
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            return None
        socket = Path(runtime) / socket
    if not socket.is_socket():
        return None
    # The script installer owns this client inside the private venv, not the
    # Windows data directory. Never add its libraries or binaries to PATH.
    managed = Path(sys.prefix) / "share" / "winpodx" / "freerdp" / "bin" / "sdl3-freerdp"
    if managed.is_file() and _sdl_wayland_has_rail(str(managed), str(socket)):
        return str(managed), "sdl-wayland"
    for name in _SDL_CLIENT_NAMES:
        binary = shutil.which(name)
        if binary and _sdl_wayland_has_rail(binary, str(socket)):
            return binary, "sdl-wayland"
    return None


# Flatpak `run` options for com.freerdp.FreeRDP. Two things have to be right or
# the client silently degrades inside the sandbox:
#   * --command=xfreerdp — preserve WinPodX's current X11 RemoteApp path rather
#     than the app's default SDL command. Native SDL RAIL policy is tracked
#     separately in #299.
#   * the sockets / device / network / filesystem holes every winpodx RDP flag
#     needs, so clipboard / sound / printer / display / drive-redirection
#     (\\tsclient\home + \\tsclient\media) and the localhost RDP connection all
#     work the same as a native client:
#       /v:127.0.0.1     -> --share=network
#       RAIL + +clipboard -> --socket=x11 (RAIL needs X11/XWayland) + --socket=wayland
#       /sound           -> --socket=pulseaudio
#       /printer         -> --socket=cups
#       /scale + display -> --device=dri
#       /drive:media + \\tsclient\home -> --filesystem=home + the media mount roots
_FLATPAK_RUN_OPTS = (
    "--command=xfreerdp "
    "--share=network "
    "--socket=x11 --socket=wayland "
    "--socket=pulseaudio "
    "--socket=cups "
    "--device=dri "
    "--filesystem=home "
    "--filesystem=/run/media --filesystem=/media --filesystem=/mnt"
)
_FLATPAK_FREERDP_CMD = f"flatpak run {_FLATPAK_RUN_OPTS} com.freerdp.FreeRDP"


def _find_flatpak_freerdp() -> tuple[str, str] | None:
    """The Flatpak FreeRDP (``com.freerdp.FreeRDP``) if installed.

    Returns the full ``flatpak run`` invocation that forces the RAIL-capable
    ``xfreerdp`` binary and opens the sandbox holes winpodx's RDP flags need
    (clipboard / sound / printer / display / drive redirection / network) — so
    the Flatpak behaves like a native client, not a degraded full-desktop one.
    """
    try:
        result = subprocess.run(
            ["flatpak", "list", "--app", "--columns=application"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and "com.freerdp.FreeRDP" in result.stdout:
            return (_FLATPAK_FREERDP_CMD, "flatpak")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def find_freerdp(prefer: str = "auto", *, remoteapp: bool = False) -> tuple[str, str] | None:
    """Locate a FreeRDP 3+ client, honouring a source preference.

    ``prefer``:
      * With ``remoteapp=True``, ``"auto"`` first tries SDL3 FreeRDP
        3.33.1+ on the current native Wayland display.
      * ``"auto"`` (default) — prefer native ``xfreerdp`` when it meets the
        RAIL version floor, otherwise use the self-contained Flatpak client.
        An older native client remains the fallback when Flatpak is absent.
      * ``"native"`` — force the native client first, Flatpak only as fallback
        (for hosts where the Flatpak sandbox is a problem).
      * ``"flatpak"`` — force the Flatpak (fall back to native only if the
        Flatpak isn't installed); set via ``cfg.rdp.freerdp_source``.

    Override per install via ``cfg.rdp.freerdp_source``. Returns ``(path_or_cmd,
    kind)`` or ``None``. Success is cached per-preference; a miss is not cached
    so a mid-session install is still picked up.
    """
    pref = prefer if prefer in ("auto", "native", "flatpak") else "auto"
    if pref == "auto" and remoteapp and (sdl := _find_wayland_sdl()) is not None:
        return sdl
    cached = _FREERDP_CACHE.get(pref)
    if cached is not None:
        return cached

    if pref == "native":
        # Forced native: try it first, fall back to the Flatpak if absent.
        found = _find_native_freerdp() or _find_flatpak_freerdp()
    elif pref == "flatpak":
        found = _find_flatpak_freerdp() or _find_native_freerdp()
    else:
        native = _find_native_freerdp()
        native_version = (
            _probe_freerdp_version(native)
            if native is not None and native[1] == "xfreerdp"
            else None
        )
        if native_version is not None and native_version >= FREERDP_RAIL_FLOOR:
            found = native
        else:
            found = _find_flatpak_freerdp() or native

    if found is not None:
        _FREERDP_CACHE[pref] = found
    return found


def _select_launch_client(
    cfg: Config, is_remoteapp: bool, multimon_override: str | None
) -> tuple[str, str] | None:
    monitor_mode = multimon_override if multimon_override is not None else cfg.rdp.multimon
    # SDL advertises every output automatically and cannot implement the
    # the legacy single-monitor "off" strategy.
    return find_freerdp(
        prefer=cfg.rdp.freerdp_source,
        remoteapp=is_remoteapp and monitor_mode != "off",
    )


def _wayland_rail_app_ids() -> str:
    """Map RAIL identities to installed desktop IDs and optional local raster icons."""
    from pathlib import PureWindowsPath

    from winpodx.core.app import list_available_apps
    from winpodx.desktop.entry import _png_dimensions
    from winpodx.utils.paths import applications_dir

    desktop_dir = applications_dir()
    ids: dict[str, str] = {}
    icons: dict[str, str] = {}
    ascii_lower = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
    ambiguous: set[str] = set()
    for app in list_available_apps():
        desktop_id = f"winpodx-{app.name}"
        if app.hidden or not (desktop_dir / f"{desktop_id}.desktop").is_file():
            continue
        aumid = app.launch_uri.strip()
        exe = PureWindowsPath(app.executable)
        if _is_valid_aumid(aumid):
            identities = (aumid,)
        elif exe.is_absolute() and exe.suffix.lower() == ".exe":
            identities = (str(exe), exe.name)
        else:
            continue
        icon = Path(app.icon_path)
        if (
            icon.is_absolute()
            and icon.suffix.lower() == ".png"
            and not any(ord(c) < 32 or ord(c) == 127 for c in str(icon))
            and not icon.is_symlink()
            and icon.is_file()
            and (dims := _png_dimensions(icon)) is not None
            and max(dims) <= 256
        ):
            icons[desktop_id] = str(icon)
        for identity in identities:
            if any(ord(c) < 32 or ord(c) == 127 for c in identity):
                continue
            key = identity.translate(ascii_lower)
            if ids.setdefault(key, desktop_id) != desktop_id:
                ambiguous.add(key)

    # Keep the environment entry below Linux's per-string execve limit, even
    # when discovery feeds unusually long paths. Include only complete rows.
    rows: list[str] = []
    remaining = 64 * 1024
    for key, desktop_id in ids.items():
        if key in ambiguous:
            continue
        row = f"{key}\t{desktop_id}"
        if icon_path := icons.get(desktop_id):
            row += f"\t{icon_path}"
        row += "\n"
        size = len(row.encode())
        if size <= remaining:
            rows.append(row)
            remaining -= size
    return "".join(rows)


def _resolve_password(cfg: Config) -> str:
    """Resolve the RDP password from askpass or config."""
    if cfg.rdp.askpass:
        parts = shlex.split(cfg.rdp.askpass)
        if not shutil.which(parts[0]):
            log.warning("askpass binary not found: %s", parts[0])
        else:
            try:
                result = subprocess.run(
                    parts,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if result.returncode == 0 and result.stdout.strip():
                    return result.stdout.strip()
            except (subprocess.TimeoutExpired, FileNotFoundError):
                log.warning("askpass command failed")

    return cfg.rdp.password


def _resolve_home_share(cfg: Config) -> str | None:
    """Host directory to expose to the guest as ``\\tsclient\\home``, or None.

    ``None`` means "share the whole ``$HOME``" — the default / legacy
    behaviour, driven by FreeRDP's ``+home-drive``. A non-empty
    ``cfg.pod.home_share`` (already sanitised to an absolute path by
    ``PodConfig.__post_init__``) means share only that directory instead,
    so ``\\tsclient\\home`` maps to the chosen folder rather than ``$HOME``
    (#758). The returned path is ``expanduser()``-expanded and ready to hand
    to FreeRDP's ``/drive:home,<path>``.
    """
    raw = (getattr(cfg.pod, "home_share", "") or "").strip()
    if not raw:
        return None
    return str(Path(raw).expanduser())


def _is_under_home(path: str) -> bool:
    """Whether ``path`` lives under ``$HOME`` (either as-is or resolved)."""
    p = Path(path)
    for home in {Path.home(), Path.home().resolve()}:
        try:
            p.relative_to(home)
            return True
        except ValueError:
            continue
    return False


# #833: guest-side launcher that opens a host file with a Win32 app. install.bat
# stages it on first boot and provisioner._apply_vbs_launchers() re-stages it on
# existing pods; both target C:\Users\Public\winpodx\launchers\ because Public is
# writable for the guest agent while C:\OEM is SYSTEM-owned.
_LAUNCH_FILE_VBS = "C:\\Users\\Public\\winpodx\\launchers\\launch_file.vbs"


def _file_wrapper_payload(cfg: Config, app_executable: str, file_path: str) -> str:
    """RemoteApp cmd payload opening ``file_path`` with ``app_executable``.

    #833: a Win32 file open is ONE wscript.exe RemoteApp invocation of the
    staged ``launch_file.vbs``. The VBS decodes both Base64 args, polls
    ``FileExists`` on the UNC (``\\\\tsclient`` shares take a moment to attach),
    then runs the target exe with it.

    The target executable and the exact UNC travel as two separate
    Base64(UTF-8) argv tokens so spaces, commas and Unicode in either
    survive byte-exact: a raw UNC would be torn apart by FreeRDP 3's
    ``/app:`` sub-key parser (which splits on commas before quotes apply)
    and by the guest's own command-line tokenisation (#473). Base64 is
    argv-safe on both FreeRDP 2 and 3 and decodes in the guest without any
    shell involvement.

    Raises the same ``Cannot open file: ...`` RuntimeError as the raw-UNC
    path it replaces when ``linux_to_unc`` cannot map the host path.
    """
    try:
        unc_path = linux_to_unc(file_path, cfg.pod.home_share)
    except ValueError as e:
        raise RuntimeError(f"Cannot open file: {e}") from e
    exe_b64 = base64.b64encode(app_executable.encode("utf-8")).decode("ascii")
    unc_b64 = base64.b64encode(unc_path.encode("utf-8")).decode("ascii")
    return f"{_LAUNCH_FILE_VBS} {exe_b64} {unc_b64}"


def build_rdp_command(
    cfg: Config,
    app_executable: str | None = None,
    file_path: str | None = None,
    auto_scale: bool = True,
    launch_uri: str | None = None,
    wm_class_hint: str | None = None,
    default_args: str | None = None,
    extra_args: str = "",
    scale_override: int | None = None,
    multimon_override: str | None = None,
    _client: tuple[str, str] | None = None,
    _child_env: Mapping[str, str] | None = None,
) -> tuple[list[str], str]:
    """Build the FreeRDP command line for launching an app.

    For classic Win32 apps, pass ``app_executable`` (and optionally
    ``file_path``). For UWP/MSIX apps, pass ``launch_uri`` containing
    the AUMID (e.g. ``"Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"``);
    the builder forwards ``explorer.exe shell:AppsFolder\\<AUMID>`` as
    the RemoteApp program. ``wm_class_hint`` overrides the default
    ``/wm-class`` (exe stem) so the Linux window lines up with the
    discovered app's desktop entry rather than ``explorer``.

    ``scale_override`` / ``multimon_override`` are per-app RDP overrides (#692):
    when set (not ``None``) they take precedence over ``cfg.rdp.scale`` /
    ``cfg.rdp.multimon`` for this launch WITHOUT mutating the shared ``cfg``.
    With both left ``None`` the emitted argv is byte-for-byte unchanged.
    """
    is_remoteapp = bool(app_executable or launch_uri)
    monitor_mode = multimon_override if multimon_override is not None else cfg.rdp.multimon
    found = _client or _select_launch_client(cfg, is_remoteapp, multimon_override)
    if not found:
        raise RuntimeError("FreeRDP 3+ not found. Install xfreerdp3 or xfreerdp.")

    # An empty username is never a valid RDP launch: xfreerdp would fall back to
    # an interactive credential prompt, which under a GUI / no-tty launch dies
    # with "set_terminal_nonblock: tcgetattr() failed with Inappropriate ioctl
    # for device" and ERRCONNECT_CONNECT_CANCELLED — the cryptic "ioctl error"
    # users hit when setup left the config without credentials (#569). Fail fast
    # with a clear, actionable message instead of launching a broken command.
    if not (cfg.rdp.user or "").strip():
        raise RuntimeError(
            "Windows credentials are not configured (empty username). "
            "Run `winpodx setup` to provision the guest, or set one with "
            "`winpodx config set rdp.user <name>`."
        )

    # Same empty-credential guard for the password: without /p: or /from-stdin
    # xfreerdp falls back to an interactive prompt and dies with the same
    # "Inappropriate ioctl for device" / ERRCONNECT_CONNECT_CANCELLED under a
    # GUI launch. Allow an empty password only when an askpass helper is
    # configured to supply it at runtime.
    if not (cfg.rdp.password or "").strip() and not (cfg.rdp.askpass or "").strip():
        raise RuntimeError(
            "Windows password is not configured (empty password) and no "
            "askpass command is set. Set one with "
            "`winpodx config set rdp.password <password>` or configure "
            "`rdp.askpass` to retrieve it interactively."
        )

    binary, variant = found

    # #758: which host dir the guest sees as \\tsclient\home. None = the whole
    # $HOME (default). A set value shares only that directory instead.
    home_share = _resolve_home_share(cfg)

    # FreeRDP runs directly on the host. Rootless podman publishes the
    # container's 3389 to the host's 127.0.0.1:<rdp_port> via pasta /
    # slirp4netns, which is reachable from the host loopback without
    # entering the container's net namespace. The legacy `podman unshare
    # --rootless-netns` wrap put FreeRDP *inside* the container's net ns
    # where the host-side publish is invisible -- which broke the launch
    # on modern podman + pasta (Ubuntu/Kubuntu 26.04 default). See #214.
    cmd: list[str] = shlex.split(binary) if variant == "flatpak" else [binary]

    # #758: the Flatpak FreeRDP sandbox only exposes $HOME (--filesystem=home).
    # A home_share OUTSIDE $HOME (e.g. /data/windows-share) would be invisible
    # to the sandboxed client, so punch a matching --filesystem=<dir> hole. A
    # share UNDER $HOME is already covered by --filesystem=home (no extra
    # needed); the native client has no sandbox so this is flatpak-only.
    if variant == "flatpak" and home_share is not None and not _is_under_home(home_share):
        # Flatpak run options must precede the app id — insert before it.
        _app_id = "com.freerdp.FreeRDP"
        _insert_at = cmd.index(_app_id) if _app_id in cmd else len(cmd)
        cmd.insert(_insert_at, f"--filesystem={home_share}")

    cmd += [
        f"/v:{cfg.rdp.ip}:{cfg.rdp.port}",
        f"/u:{cfg.rdp.user}",
    ]
    if variant == "sdl-wayland":
        # WinPodX reports launch failures itself; don't flash SDL's progress
        # window before the RemoteApp appears. FreeRDP stderr is still logged.
        cmd.append("-sdl-connection-dialog")

    if cfg.rdp.domain:
        cmd.append(f"/d:{cfg.rdp.domain}")

    # \\tsclient\home mapping (#758): the whole $HOME via +home-drive (default,
    # unchanged) or only cfg.pod.home_share via an explicit /drive:home,<path>.
    cmd.append("+home-drive" if home_share is None else f"/drive:home,{home_share}")
    cmd += [
        "+clipboard",
        "-wallpaper",
        "/sound:sys:alsa",
        "/printer",
        "/dynamic-resolution",
    ]

    if is_remoteapp:
        cmd.remove("/dynamic-resolution")

    # SDL3 RAIL announces each Wayland output itself. /span flattens the
    # layout and is rejected with /app on FreeRDP 3.33.1+.
    # Keep the legacy X11 monitor strategy and the explicit /multimon option.
    if is_remoteapp:
        if monitor_mode == "span" and variant != "sdl-wayland":
            from winpodx.display.layout import has_mixed_scale

            if has_mixed_scale() is True:
                log.warning(
                    "Host monitors run at different scales; pinning the "
                    "RemoteApp to the primary monitor. FreeRDP RAIL can't span "
                    "mixed-scale monitors (a window dragged to the other one "
                    "freezes) -- set both monitors to the same scale to use "
                    "them together."
                )
                # No /span: single (primary) monitor desktop, stable there.
            else:
                cmd.append("/span")
        elif monitor_mode == "multimon":
            cmd.append("/multimon")

    # Share a directory as \\tsclient\media when enabled so the guest's USB
    # desktop shortcut resolves: the real removable-media base when mounted,
    # else an empty placeholder. Users can disable this host-data boundary.
    if cfg.rdp.media_drive_enabled:
        cmd.append(f"/drive:media,{_media_redirect_base()}")

    # #692: a per-app scale override wins over the global cfg value.
    cmd.append(f"/scale:{scale_override if scale_override is not None else cfg.rdp.scale}")

    # Windows DPI scaling (0 = let Windows decide)
    if cfg.rdp.dpi > 0:
        cmd.append(f"/scale-desktop:{cfg.rdp.dpi}")

    # /p: exposes the password in /proc/pid/cmdline (same-uid-readable only);
    # /from-stdin:force is not viable under GUI launches (no controlling tty).
    password = _resolve_password(cfg)
    if password:
        cmd.append(f"/p:{password}")
        password = ""  # signal launch_app to skip stdin write

    # FreeRDP advertises RAIL language/IME synchronization on Linux even though
    # its X11 client does not implement it completely. Windows then leaves IME
    # candidate windows stuck after text is committed (#815). Clear only that
    # capability bit (0x08) from FreeRDP's default 0xff mask; full-desktop RDP
    # does not use RAIL and must keep its default capabilities.
    if app_executable or launch_uri:
        cmd.append("/tune:FreeRDP_RemoteApplicationSupportMask:0xf7")

    # RemoteApp (RAIL) launch; requires fDisabledAllowList=1 set by install.bat.
    if launch_uri:
        # UWP/MSIX: launch via the hidden VBS wrapper rather than
        # `explorer.exe shell:AppsFolder\<AUMID>`. The legacy explorer.exe
        # path triggers a brief explorer RemoteApp window before the UWP
        # frame appears — that's the "PowerShell-like flash" users see on
        # Calculator / Settings / Terminal. wscript.exe is GUI-subsystem
        # (no console) and launch_uwp.vbs activates the AUMID via
        # IApplicationActivationManager directly, so the UWP frame is the
        # only window the RemoteApp client paints.
        #
        # The AUMID must be a bare package-family!app-id token — reject
        # anything that looks like a flag payload or embeds separators
        # FreeRDP treats specially ("," splits /app sub-args).
        aumid = launch_uri.strip()
        if not _is_valid_aumid(aumid):
            raise RuntimeError(f"Invalid UWP AUMID: {aumid!r}")
        # Single source of truth shared with the .desktop StartupWMClass.
        wm_class = resolve_wm_class(app_executable, wm_class_hint, launch_uri)
        app_arg = (
            f"/app:program:wscript.exe,name:{wm_class},"
            f"cmd:C:\\Users\\Public\\winpodx\\launchers\\launch_uwp.vbs {aumid}"
        )
        cmd.append(app_arg)
        cmd.append(f"/wm-class:{wm_class}")
        cmd.append("+grab-keyboard")
    elif app_executable:
        # Single source of truth shared with the .desktop StartupWMClass.
        name_token = resolve_wm_class(app_executable, wm_class_hint, launch_uri)
        # FreeRDP's RemoteApp syntax is incompatible between major
        # versions and we have to branch:
        #
        # - FreeRDP 3.x parses ``/app:`` as ``<key>:<value>,...`` —
        #   bare ``/app:C:\Path\app.exe`` is rejected with
        #   ``Unexpected keyword`` at the ``C:`` prefix (the parser
        #   reads ``C`` as an unknown sub-key). The COMBINED form
        #   ``/app:program:PATH,name:NAME,cmd:CMD`` is the only
        #   accepted shape.
        # - FreeRDP 2.11.x (still apt default on Ubuntu 22.04 LTS)
        #   parses the combined string as a literal program path and
        #   fails to launch — Windows shell handler then falls back
        #   to Microsoft Store for unknown app names (#158, reported
        #   by @poetman, verified with manual xfreerdp invocations).
        #   FreeRDP 2 only accepts SEPARATE flags ``/app:PATH``,
        #   ``/app-name:NAME``, ``/app-cmd:CMD``.
        #
        # ``freerdp_major_version()`` caches the probe so this branch
        # only spawns the version-check subprocess once per process.
        if variant == "sdl-wayland" or freerdp_major_version() >= 3:
            if file_path and not url_scheme_of(file_path):
                # #833: a real Win32 file open (anything that is NOT a
                # routable scheme -- including the denylisted file: URI,
                # which linux_to_unc decodes back to a path) goes through
                # one wscript.exe invocation of the staged launch_file.vbs
                # instead of the app's own cmd:. The VBS polls for the
                # \\tsclient\... UNC to appear, then runs the target exe
                # with it. Target exe and UNC travel Base64(UTF-8)-encoded
                # because this combined form splits the /app: value on
                # commas BEFORE quotes apply -- a raw UNC with a space
                # (#473) or comma would be torn apart here.
                cmd.append(
                    f"/app:program:wscript.exe,name:{name_token},"
                    f"cmd:{_file_wrapper_payload(cfg, app_executable, file_path)}"
                )
            else:
                # FreeRDP 3: combined sub-arg form. Comma in ``default_args``
                # would collide with FreeRDP's sub-arg separator, so it is
                # sanitised to spaces. ``cmd:`` accepts a URL (file
                # paths were routed to the wrapper branch above) or a CLI
                # string (Explorer ``shell:Desktop``).
                #
                # ``app_executable`` is interpolated into the same ``/app:``
                # arg, so a comma in the path would inject a spurious sub-key
                # (same hazard ``default_args`` is sanitised for below). Strip
                # commas to spaces here too before building the combined arg.
                program_token = app_executable.replace(",", " ")
                app_arg = f"/app:program:{program_token},name:{name_token}"
                if file_path:
                    # #421/#694: a URL (mailto:, https:, slack:, ...) is handed to
                    # the app verbatim, NOT mapped to a $HOME UNC (linux_to_unc only
                    # maps file paths + would raise). Same comma/quote sanitising as
                    # before -- a comma splits the /app: value into sub-keys.
                    app_arg += f',cmd:"{sanitize_url_arg(file_path)}"'
                elif default_args:
                    sanitized = default_args.replace(",", " ")
                    app_arg += f",cmd:{sanitized}"
                cmd.append(app_arg)
        else:
            # FreeRDP 2: separate flags. Commas inside ``/app-cmd:``
            # are safe because each flag is its own argv entry.
            if file_path and not url_scheme_of(file_path):
                # #833: real file open -> the same wscript + launch_file.vbs
                # wrapper as FreeRDP 3 (see that branch); the Base64 payload
                # is argv-safe in the separate-flag form too.
                cmd.append("/app:wscript.exe")
                cmd.append(f"/app-name:{name_token}")
                cmd.append(f"/app-cmd:{_file_wrapper_payload(cfg, app_executable, file_path)}")
            else:
                cmd.append(f"/app:{app_executable}")
                cmd.append(f"/app-name:{name_token}")
                if file_path:
                    # #421/#694: URL handed to the app verbatim (see FreeRDP 3 branch).
                    cmd.append(f'/app-cmd:"{sanitize_url_arg(file_path)}"')
                elif default_args:
                    cmd.append(f"/app-cmd:{default_args}")
        cmd.append(f"/wm-class:{name_token}")
        cmd.append("+grab-keyboard")

    # Managed guests force SecurityLayer=2; match their TLS-only configuration.
    # Manual hosts may require NLA. Keep TLS/NLA negotiable there but never
    # fall back to legacy RDP security, which bypasses TLS certificate checks.
    # /sec is not in the extra_flags allowlist.
    if cfg.pod.backend in ("podman", "docker"):
        cmd.append("/sec:tls")
    elif variant == "sdl-wayland":
        # The Wayland client selector already verified the FreeRDP 3 SDL floor.
        cmd.append("/sec:rdp:off")
    else:
        version = _probe_freerdp_version(found, env=_child_env)
        if version is None:
            raise RuntimeError(
                tr(
                    "Cannot determine the FreeRDP version. Check the selected client with "
                    "{command} before making a secure manual connection."
                ).format(command=shlex.join(_freerdp_version_command(found)))
            )
        cmd.append("/sec:rdp:off" if version[0] >= 3 else "-sec-rdp")

    if cfg.rdp.ip in ("127.0.0.1", "localhost", "::1"):
        cmd.append("/cert:ignore")
    else:
        cmd.append("/cert:tofu")

    if cfg.rdp.extra_flags:
        cmd += _filter_extra_flags(cfg.rdp.extra_flags)

    # Per-launch override (CLI --extra-args / GUI per-launch). Appended AFTER
    # the global extra_flags so a per-launch flag wins over a global default
    # when FreeRDP ties on duplicate flags. Goes through the same allowlist
    # so callers can't smuggle unsafe flags via this path.
    if extra_args:
        cmd += _filter_extra_flags(extra_args)

    if variant == "sdl-wayland" and "/span" in cmd:
        log.warning("Ignoring /span for native Wayland RemoteApp; SDL handles the monitor layout.")
        cmd = [flag for flag in cmd if flag != "/span"]

    # #660: auto-propagate cfg.pod.keyboard to FreeRDP as /kbd:layout, but only
    # when the user hasn't already supplied a /kbd via extra_flags (their flag
    # wins) and the locale maps to a non-default layout (see _auto_kbd_flag).
    if not any(c.startswith("/kbd") for c in cmd):
        kbd = _auto_kbd_flag(cfg)
        if kbd:
            cmd.append(kbd)

    return cmd, password


# Allowlist: bare toggles, value-regex, device-redirection strict set.
# Exact-match flags (no :arg payload tolerated).
_BARE_FLAGS: frozenset[str] = frozenset(
    {
        "+fonts",
        "-fonts",
        "+aero",
        "-aero",
        "+menu-anims",
        "-menu-anims",
        "+window-drag",
        "-window-drag",
        "/dynamic-resolution",
        "+toggle-fullscreen",
        "+compression",
        "-compression",
        "/compression",
        "+gestures",
        "-gestures",
        "/printer",
        # /sound, /microphone, /gfx, /rfx also accept :arg forms handled below.
        "/sound",
        "/microphone",
        "/gfx",
        "/rfx",
        "/smartcard",
        # #393 (ismikes, Ubuntu 26.04 KDE Wayland+XWayland): RAIL windows on the
        # GFX pipeline (Calculator etc.) warp / go blue / "bounce" on fast moves,
        # while plain-GDI windows (PowerShell, Notepad) are fine — and even
        # `/gfx:RFX` doesn't help, so the GFX channel surface mapping itself is
        # the culprit under XWayland. `/gfx` is an OPTIONAL-value flag, so the
        # bare disable `-gfx` (fall back to the legacy GDI path the unaffected
        # apps use) is a valid workaround — it was only ever blocked by our
        # allowlist, not by xfreerdp. Expose `+gfx` / `-gfx` as bare toggles.
        "+gfx",
        "-gfx",
        # ---- codec / graphics toggles (#126 diagnosis, 2026-05-06/07) ----
        # FreeRDP 3.x splits codec flags into BOOL (`+/-foo` toggles) vs
        # OPTIONAL/REQUIRED (`/foo:value` only). xiyeming's first test of
        # `--extra-args="-gfx-h264"` failed at FreeRDP's own cmdline
        # parser ("Unexpected keyword") because `gfx-h264` is OPTIONAL,
        # not BOOL — bare `+/-gfx-h264` is invalid syntax regardless of
        # whether the build is experimental. Same for `nsc`, `jpeg`,
        # `avc444`. The workaround xiyeming actually needs is
        # `/gfx:RFX` (force RemoteFX, skip H.264 negotiation entirely),
        # which already passes through the existing `/gfx` value-regex
        # in _SIMPLE_VALUE_FLAGS. Only the genuine BOOL toggles stay
        # in the bare allowlist.
        #
        # #380 (notnotno, FreeRDP 3.26): `progressive`, `thin-client`, and
        # `small-cache` are the SAME case as `gfx-h264` — they are `/gfx:`
        # sub-options, NOT bare `+/-` toggles. The earlier fix removed
        # `gfx-h264` but missed these siblings, so `+gfx-progressive` etc.
        # passed our allowlist only to be rejected by xfreerdp's own parser.
        # Removed; use `/gfx:progressive:on|off`, `/gfx:thin-client:on|off`,
        # `/gfx:small-cache:on|off` instead (the `/gfx` value-regex accepts
        # all three).
        # Visual / desktop toggles (already in default cmd; expose for override).
        "+wallpaper",
        "-wallpaper",
        "+themes",
        "-themes",
        # #380: `window-position` takes coordinates (`/window-position:<x>x<y>`),
        # it is not a bare toggle — moved to _SIMPLE_VALUE_FLAGS below.
        "+decorations",
        "-decorations",
        # Input grab / mouse-keyboard policy.
        "+grab-keyboard",
        "-grab-keyboard",
        "+grab-mouse",
        "-grab-mouse",
        "+mouse-relative",
        "-mouse-relative",
        # Connection robustness.
        "+async-update",
        "-async-update",
        "+async-channels",
        "-async-channels",
        "+auto-reconnect",
        "-auto-reconnect",
        # #380 (notnotno, FreeRDP 3.26, reopened 2026-06-11): the cache toggles
        # are the SAME case as the gfx-* siblings above — FreeRDP 3.x folds them
        # into the `/cache:` option (`/cache:bitmap:on|off`, `/cache:glyph:...`,
        # `/cache:offscreen:...`, `/cache:codec:rfx|nsc`), so the bare FreeRDP-2
        # spellings `+/-bitmap-cache`, `+/-offscreen-cache`, `+/-glyph-cache`
        # passed our allowlist only to be rejected by xfreerdp's own parser.
        # Removed; the `/cache` value-regex in _SIMPLE_VALUE_FLAGS accepts the
        # correct forms.
        # Multi-monitor / repaint experiments (RAIL window-move corruption,
        # 2026-05-30). Bare forms; the value forms (/multimon:force, /gdi:sw,
        # /smart-sizing:WxH, /monitors:0,1) live in _SIMPLE_VALUE_FLAGS below.
        # `/multimon` advertises the full host monitor layout to the session so
        # a RAIL window dragged between monitors stays inside a geometry the
        # guest knows; `/smart-sizing` rescales on the client to fight blur
        # across mixed-DPI monitors.
        "/multimon",
        "/span",
        "/smart-sizing",
        "+multitouch",
    }
)

# <flag>:<value> pairs validated by per-flag fullmatch regex.
_SIMPLE_VALUE_FLAGS: dict[str, re.Pattern[str]] = {
    # Display / scaling: small positive integers only.
    "/scale": re.compile(r"[1-9][0-9]{0,3}"),
    "/scale-desktop": re.compile(r"[1-9][0-9]{0,3}"),
    "/scale-device": re.compile(r"[1-9][0-9]{0,3}"),
    "/size": re.compile(r"[1-9][0-9]{1,4}x[1-9][0-9]{1,4}"),
    "/w": re.compile(r"[1-9][0-9]{1,4}"),
    "/h": re.compile(r"[1-9][0-9]{1,4}"),
    "/bpp": re.compile(r"(8|15|16|24|32)"),
    # Documented FreeRDP keywords only.
    "/network": re.compile(r"(modem|broadband|broadband-low|broadband-high|wan|lan|auto)"),
    "/codec": re.compile(r"[a-zA-Z0-9_-]{1,32}"),
    # /sound:sys:alsa and similar; bounded identifier pairs, no file paths.
    "/sound": re.compile(r"[a-zA-Z0-9_-]{1,16}(:[a-zA-Z0-9_-]{1,16}){0,3}"),
    "/microphone": re.compile(r"[a-zA-Z0-9_-]{1,16}(:[a-zA-Z0-9_-]{1,16}){0,3}"),
    "/gfx": re.compile(r"[a-zA-Z0-9_,:+-]{1,64}"),
    # /kbd layout/lang/sub-options; comma-joined combos like
    # /kbd:layout:0x00020409,lang:0x00000413 or legacy /kbd:us.
    "/kbd": re.compile(r"[a-zA-Z0-9_,:+-]{1,64}"),
    "/rfx": re.compile(r"[a-zA-Z0-9_-]{1,32}"),
    # Documented log levels only; rejects wildcard scopes like TRACE:FOO.
    "/log-level": re.compile(r"(OFF|FATAL|ERROR|WARN|INFO|DEBUG|TRACE)", re.IGNORECASE),
    # Multi-monitor / repaint experiments (RAIL window-move corruption).
    "/multimon": re.compile(r"force"),  # /multimon:force
    "/gdi": re.compile(r"(sw|hw)"),  # software vs hardware GDI repaint
    "/monitors": re.compile(r"[0-9]{1,2}(,[0-9]{1,2}){0,7}"),  # /monitors:0,1
    "/smart-sizing": re.compile(r"[1-9][0-9]{1,4}x[1-9][0-9]{1,4}"),  # /smart-sizing:WxH
    "/window-position": re.compile(r"[0-9]{1,5}x[0-9]{1,5}"),  # /window-position:<x>x<y> (#380)
    # /cache:bitmap:on|off, /cache:glyph:..., /cache:offscreen:..., /cache:codec:rfx|nsc,
    # /cache:persist (and comma-joined combos). FreeRDP-3 replacement for the bare
    # +/-{bitmap,offscreen,glyph}-cache toggles (#380). `persist-file:<path>` is
    # intentionally NOT accepted — no file paths through the extra-args allowlist.
    "/cache": re.compile(
        r"(?:(?:bitmap|glyph|offscreen):(?:on|off)|codec:(?:rfx|nsc)|persist)"
        r"(?:,(?:(?:bitmap|glyph|offscreen):(?:on|off)|codec:(?:rfx|nsc)|persist))*"
    ),
}

# Device-redirection allowlist; empty set rejects all :value forms.
_STRICT_PATTERN_FLAGS: dict[str, frozenset[str]] = {
    "/drive": frozenset({"home", "media"}),
    "/usb": frozenset({"auto"}),
    "/serial": frozenset(),
    "/parallel": frozenset(),
    "/smartcard": frozenset(),
}


def _validate_flag(part: str) -> bool:
    """Return True if part is an allowed FreeRDP flag token."""
    if part in _BARE_FLAGS:
        return True

    if ":" not in part:
        return False
    flag, _, value = part.partition(":")

    if flag in _STRICT_PATTERN_FLAGS:
        allowed = _STRICT_PATTERN_FLAGS[flag]
        # Reject separators used to smuggle host paths (e.g. /drive:x,/etc).
        if "," in value or "/" in value or "\\" in value:
            return False
        return value in allowed

    pattern = _SIMPLE_VALUE_FLAGS.get(flag)
    if pattern is None:
        return False
    return pattern.fullmatch(value) is not None


def _filter_extra_flags(flags_str: str) -> list[str]:
    """Filter extra_flags to only allow safe FreeRDP switches."""
    parts = shlex.split(flags_str)
    safe: list[str] = []
    for part in parts:
        if _validate_flag(part):
            safe.append(part)
        else:
            log.warning("Blocked unsafe extra_flag: %s", part)
    return safe


# #660: map the dockur-style ``cfg.pod.keyboard`` locale (the value that also
# drives the guest install KEYBOARD env) to a Windows keyboard-layout ID so we
# can hand FreeRDP a ``/kbd:layout:0x...`` flag. Keyed by lower-cased culture
# name; the bare two-letter language is also accepted as a fallback for the
# most common locales. KLIDs are the standard low-word == primary-LCID form.
_KEYBOARD_LCID: dict[str, str] = {
    "en-us": "00000409",
    "en-gb": "00000809",
    "de-de": "00000407",
    "de": "00000407",
    "de-ch": "00000807",
    "fr-fr": "0000040c",
    "fr": "0000040c",
    "fr-ca": "00000c0c",
    "fr-ch": "0000100c",
    "es-es": "0000040a",
    "es": "0000040a",
    "es-mx": "0000080a",
    "it-it": "00000410",
    "it": "00000410",
    "pt-br": "00000416",
    "pt-pt": "00000816",
    "pt": "00000816",
    "nl-nl": "00000413",
    "nl": "00000413",
    "ru-ru": "00000419",
    "ru": "00000419",
    "ja-jp": "00000411",
    "ja": "00000411",
    "ko-kr": "00000412",
    "ko": "00000412",
    "zh-cn": "00000804",
    "zh-tw": "00000404",
    "pl-pl": "00000415",
    "pl": "00000415",
    "sv-se": "0000041d",
    "sv": "0000041d",
    "nb-no": "00000414",
    "no": "00000414",
    "da-dk": "00000406",
    "da": "00000406",
    "fi-fi": "0000040b",
    "fi": "0000040b",
    "cs-cz": "00000405",
    "cs": "00000405",
    "hu-hu": "0000040e",
    "hu": "0000040e",
    "tr-tr": "0000041f",
    "tr": "0000041f",
    "el-gr": "00000408",
    "el": "00000408",
    "he-il": "0000040d",
    "he": "0000040d",
    "ar-sa": "00000401",
    "ar": "00000401",
    "th-th": "0000041e",
    "th": "0000041e",
    "uk-ua": "00000422",
    "uk": "00000422",
    "ro-ro": "00000418",
    "ro": "00000418",
    "sk-sk": "0000041b",
    "sk": "0000041b",
    "bg-bg": "00000402",
    "bg": "00000402",
    "hr-hr": "0000041a",
    "hr": "0000041a",
    "sl-si": "00000424",
    "sl": "00000424",
    "et-ee": "00000425",
    "et": "00000425",
    "lv-lv": "00000426",
    "lv": "00000426",
    "lt-lt": "00000427",
    "lt": "00000427",
}


def _auto_kbd_flag(cfg: Config) -> str | None:
    """Derive a ``/kbd:layout:0x...`` flag from ``cfg.pod.keyboard`` (#660).

    Returns ``None`` (no flag — FreeRDP keeps auto-detecting the host XKB
    layout) when the value is unset, the ``en-US`` default, or unmapped. We
    deliberately skip the default so users who never touched the setting but run
    a non-US host keyboard are not silently forced onto the US layout.
    """
    raw = (getattr(cfg.pod, "keyboard", "") or "").strip()
    if not raw or raw.lower() == "en-us":
        return None
    key = raw.lower()
    lcid = _KEYBOARD_LCID.get(key) or _KEYBOARD_LCID.get(key.split("-")[0])
    if not lcid:
        log.debug("No FreeRDP /kbd mapping for keyboard=%r; leaving auto-detect", raw)
        return None
    return f"/kbd:layout:0x{lcid}"


def _find_existing_session(app_name: str) -> RDPSession | None:
    """Check if an RDP session for this app is already running."""
    from winpodx.core.process import is_freerdp_pid

    pid_file = runtime_dir() / f"{app_name}.cproc"
    if not pid_file.exists():
        return None

    try:
        pid = int(pid_file.read_text().strip())
    except (ValueError, OSError):
        pid_file.unlink(missing_ok=True)
        return None

    # Must be a live freerdp/xfreerdp process (guard against PID reuse).
    if not is_freerdp_pid(pid):
        pid_file.unlink(missing_ok=True)
        return None

    log.info(
        "Reusing existing RDP session for %s (pid %d)",
        app_name,
        pid,
    )
    return RDPSession(app_name=app_name)


def _focus_existing_desktop(session: RDPSession) -> bool:
    """Request activation of a tracked desktop's PID-owned X11/XWayland window."""
    from winpodx.core.process import is_freerdp_pid

    try:
        pid = int(session.pid_file.read_text().strip())
        if pid <= 0 or not is_freerdp_pid(pid):
            return False
        env = resolve_x11_environment().env
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if not env.get("DISPLAY"):
        return False

    wmctrl = shutil.which("wmctrl")
    if wmctrl:
        try:
            windows = subprocess.run(
                [wmctrl, "-lp"], capture_output=True, text=True, timeout=3, check=False, env=env
            )
            if windows.returncode == 0:
                for line in windows.stdout.splitlines():
                    fields = line.split(None, 3)
                    if (
                        len(fields) >= 3
                        and fields[2] == str(pid)
                        and re.fullmatch(r"0x[0-9a-fA-F]+", fields[0])
                        and int(fields[0], 16) > 0
                    ):
                        activated = subprocess.run(
                            [wmctrl, "-i", "-a", fields[0]],
                            capture_output=True,
                            text=True,
                            timeout=3,
                            check=False,
                            env=env,
                        )
                        if activated.returncode == 0:
                            return True
                        break
        except (OSError, subprocess.SubprocessError):
            pass

    xdotool = shutil.which("xdotool")
    if xdotool:
        try:
            windows = subprocess.run(
                [xdotool, "search", "--onlyvisible", "--pid", str(pid)],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                env=env,
            )
            if windows.returncode == 0:
                for window in windows.stdout.splitlines():
                    if re.fullmatch(r"[0-9]+", window) and int(window) > 0:
                        return (
                            subprocess.run(
                                [xdotool, "windowactivate", window],
                                capture_output=True,
                                text=True,
                                timeout=3,
                                check=False,
                                env=env,
                            ).returncode
                            == 0
                        )
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def _reuse_existing_session(session: RDPSession) -> RDPSession:
    if session.app_name == "desktop":
        if _focus_existing_desktop(session):
            log.info("Requested activation of the existing RDP desktop window")
        else:
            from winpodx.desktop.notify import send_notification

            message = tr(
                "The desktop session is already running, but its window could not be activated. "
                "Switch to the existing FreeRDP window."
            )
            log.warning("%s", message)
            try:
                send_notification("WinPodX", message)
            except (OSError, subprocess.SubprocessError):
                log.debug("Could not deliver the existing-desktop notification", exc_info=True)
    return session


def _reaper_thread(session: RDPSession) -> None:
    """Wait for process exit and clean up the PID file."""
    proc = session.process
    if proc is None:
        return
    try:
        proc.wait()
    except (OSError, ValueError):
        pass
    finally:
        session.pid_file.unlink(missing_ok=True)


def _read_stderr_log(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        return f"(could not read stderr log {path}: {exc})"


# A FreeRDP pre_connect failure that's a rejected host monitor layout: the
# client dies before connecting (so the app never opens). Seen on KDE Plasma 6
# Wayland + XWayland with two monitors at different fractional scales, where
# sub-pixel rounding leaves the logical rectangles non-tileable (a 1 px
# gap/overlap at the boundary, mismatched heights, desktopScale reported as 0)
# and FreeRDP refuses the spanned desktop. The cure is to retry without
# /span | /multimon -- as an explicit /size desktop spanning both monitors when
# the X-screen extent is known, else single-monitor.
_MULTIMON_PRECONNECT_RE = re.compile(
    r"ERRCONNECT_PRE_CONNECT_FAILED|freerdp_pre_connect failed",
    re.IGNORECASE,
)


def _early_exit_stderr(session: RDPSession, *, settle: float = 0.5) -> str | None:
    """Return FreeRDP's stderr if it died right after a successful spawn.

    Returns ``None`` while the client is still alive after the settle window.
    Used to surface clients that crash on connect (and, for a multi-monitor
    span rejection, to drive the single-monitor retry in :func:`launch_app`).
    """
    import time

    proc = session.process
    if proc is None:
        return None

    time.sleep(settle)
    if proc.poll() is None:
        return None

    return _read_stderr_log(session.stderr_log) or "(stderr log was empty)"


def _redact_cmd_for_log(cmd: list[str]) -> str:
    """Join the FreeRDP argv for logging with any password token masked.

    xfreerdp takes the Windows password as ``/p:<pw>`` (and the gateway
    password as ``/gp:<pw>``) on the command line; don't write those to the
    log in cleartext.
    """
    out = []
    for tok in cmd:
        if tok.startswith(("/p:", "/gp:")):
            out.append(f"{tok.split(':', 1)[0]}:***")
        else:
            out.append(tok)
    return " ".join(out)


def _drain_window_setup_log(helper: subprocess.Popen) -> None:
    """Forward the detached window-setup helper's output into our log (#702).

    The helper injects ``_NET_WM_ICON`` onto the RAIL window and re-lists UWP
    windows in the taskbar. It outlives the launcher, so its output used to go
    to DEVNULL — which meant a failure left no trace anywhere and the reporter
    and I had nothing to compare. A non-zero exit is a warning; everything else
    is debug, since this runs on every RemoteApp launch.
    """
    try:
        output, _ = helper.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        log.debug("window_setup helper still running after 120s; leaving it")
        return
    except OSError as e:  # pragma: no cover - defensive
        log.debug("window_setup helper output unreadable: %s", e)
        return

    text = (output or "").strip()
    if helper.returncode:
        log.warning("window_setup helper exited %s: %s", helper.returncode, text or "(no output)")
    elif text:
        log.debug("window_setup helper: %s", text)


def _spawn_detached(
    session: RDPSession,
    cmd: list[str],
    env: Mapping[str, str] | None = None,
) -> RDPSession:
    """Acquire the PID lock and spawn a detached FreeRDP client for ``session``.

    ``env`` (#911): the child environment for the client -- the resolved X11
    snapshot from :func:`launch_app` so a recovered display reaches xfreerdp
    without mutating ``os.environ``. ``None`` keeps the historical
    inherit-``os.environ`` behaviour.

    Returns ``session`` with ``.process`` set, or — if the lock is already held
    by a concurrent launch — the live existing session (``.process is None`` on
    our handle, the caller's cue not to start a reaper). The caller owns the
    reaper / early-exit / UWP-relist steps so a failed spawn can be retried
    (e.g. dropping ``/span``) without a reaper unlinking the retry's PID file.
    """
    import fcntl

    # Open WITHOUT O_TRUNC: a plain "w" open empties the file before the real
    # PID is written, so a concurrent reader (process.py's list_active_sessions
    # / the idle monitor) could see an empty lock between flock and the write
    # and unlink the live session's lock as "corrupt". Hold the prior contents
    # until the PID is known, then ftruncate+write it as one mutation.
    session.pid_file.parent.mkdir(parents=True, exist_ok=True)
    lock_raw = os.open(session.pid_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_raw, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lock_raw)
        existing = _find_existing_session(session.app_name)
        if existing is not None:
            return _reuse_existing_session(existing)
        raise RuntimeError(f"Could not acquire lock for {session.app_name}")

    # stderr=PIPE would SIGPIPE-kill the detached client once the CLI parent
    # exits; log to a file so the session outlives us. start_new_session=True
    # puts the client in its own process group (PGID == this PID) and session.
    # The FreeRDP client is a tree -- the Flatpak path is `flatpak run` ->
    # bwrap -> xfreerdp -- and a SIGTERM to just the leader may not propagate
    # through the nested sandbox to the real xfreerdp. Owning the group lets
    # kill_session() signal the whole tree at once (os.killpg).
    err_log = session.stderr_log.open("wb")
    try:
        # Silence FreeRDP's cosmetic per-launch warning
        #   [ERROR][com.winpr.commandline] [get_next_comma]: Invalid quoted argument
        # emitted for the balanced-quote cmd:"<UNC>" form we must keep (#473) so a
        # space in the file path isn't split. The `/log-filters:...:FATAL` command
        # -line flag is parsed too late in the same commandline pass to suppress
        # its own parser's warning; the WLOG_FILTER env var is read first and does.
        # Only this one WLog tag is raised to FATAL -- other diagnostics are intact,
        # and the delivered RemoteApplicationCmdLine bytes are unchanged (#680 nit).
        spawn_env = {
            **(os.environ if env is None else env),
            "WLOG_FILTER": "com.winpr.commandline:FATAL",
        }
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_log,
            start_new_session=True,
            env=spawn_env,
        )
        err_log.close()

        session.process = proc

        # Write the PID as the only mutation: truncate then write in one shot
        # so a reader never observes a partially written / empty file.
        pid_bytes = str(proc.pid).encode()
        os.ftruncate(lock_raw, 0)
        os.lseek(lock_raw, 0, os.SEEK_SET)
        os.write(lock_raw, pid_bytes)
        os.fsync(lock_raw)
    except Exception:
        session.pid_file.unlink(missing_ok=True)
        raise
    finally:
        os.close(lock_raw)

    return session


# Session-scoped lock probe (#680/#675). A plain machine-wide `Get-Process
# LogonUI` reports LOCKED whenever ANY session shows the lock/logon screen -- a
# stale disconnected RAIL session or the autologon console -- which wrongly
# flips a perfectly-interactive app session to LOCKED and makes launch_app skip
# delivery / wait the full timeout. Instead compare SessionIds: READY iff some
# session has explorer.exe with NO LogonUI in that SAME session (an unlocked
# interactive desktop); LOCKED iff every explorer session also has a LogonUI
# (genuinely locked); NOSHELL iff no explorer at all.
_SESSION_STATE_PS = (
    "$lock = @(Get-Process LogonUI -ErrorAction SilentlyContinue | "
    "ForEach-Object { $_.SessionId }); "
    "$exp = @(Get-Process explorer -ErrorAction SilentlyContinue); "
    "if ($exp.Count -eq 0) { 'NOSHELL' } "
    "elseif (@($exp | Where-Object { $lock -notcontains $_.SessionId }).Count -gt 0) { 'READY' } "
    "else { 'LOCKED' }"
)


# Cold RemoteApp launches wait this long for the guest session to become
# interactive before creating the RAIL window (#332). Bumped from the original
# 20s because a slow guest (spinning-disk storage / low RAM) can take 60-90s to
# finish autologon after a disconnect-driven logoff, and creating the RAIL
# window mid-logon paints a stale framebuffer -- the #675 re-report ("opens a
# couple times, then the same issue") once the session has cycled. Polls every
# 2s and returns the instant the desktop is READY, so a healthy session pays no
# extra latency; only a locked/logging-on one waits.
_INTERACTIVE_WAIT_TIMEOUT = 45


def _wait_session_interactive(cfg: Config, *, timeout: int = 20) -> bool:
    """Best-effort wait until the guest console is logged in + unlocked (#332).

    Polls the **agent only** (never FreeRDP -- a FreeRDP probe would itself
    flash a RAIL window). `LogonUI.exe` running means the logon / lock screen
    is up; `explorer.exe` with no LogonUI means the desktop is interactive.

    Returns True once READY is confirmed. Returns False (and the caller
    proceeds anyway -- this only *reduces* the race, never blocks a launch)
    when the agent is unreachable or the wait times out.
    """
    try:
        from winpodx.core.agent import AgentClient, AgentError
    except Exception:  # noqa: BLE001
        return False
    client = AgentClient(cfg)
    try:
        client.health()
    except Exception:  # noqa: BLE001 -- agent down: can't gate, let caller proceed
        return False
    import time as _time

    deadline = _time.monotonic() + max(1, timeout)
    state = ""
    while _time.monotonic() < deadline:
        try:
            state = (client.exec(_SESSION_STATE_PS, timeout=10).stdout or "").strip()
        except AgentError:
            return False
        if state == "READY":
            return True
        _time.sleep(2)
    log.warning(
        "guest session not confirmed interactive within %ds (state=%r); launching RemoteApp anyway",
        timeout,
        state,
    )
    return False


def _relist_uwp_taskbar(wm_class: str) -> None:
    """Best-effort: clear FreeRDP's SKIP_TASKBAR/SKIP_PAGER on a UWP RAIL window
    so it shows in the Linux taskbar.

    A UWP app's visible frame is owned by ``ApplicationFrameHost.exe`` and
    arrives over RAIL as a ``WS_POPUP`` / dialog window, so FreeRDP's
    ``xf_SetWindowStyle()`` calls ``xf_SetWindowUnlisted()`` and stamps the X11
    window ``_NET_WM_STATE_SKIP_TASKBAR`` + ``_NET_WM_STATE_SKIP_PAGER`` (the
    same path behind the long-standing Webex Teams "not in taskbar" bug). The
    window is otherwise fine: ``/wm-class`` is session-wide so its ``res_class``
    already matches the launcher's ``StartupWMClass`` -- it's just hidden from
    the panel. We re-list it via ``wmctrl``.

    FreeRDP can re-stamp the state right after the window first maps (a single
    ``remove`` often doesn't stick -- it takes effect on the second pass), so we
    retry over a short window. X11 / XWayland only; a clean no-op when wmctrl is
    absent, no window matches, or the WM ignores the request. Never raises.
    """
    import time

    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        log.debug("wmctrl not found; cannot re-list UWP window %r in the taskbar", wm_class)
        return

    # wmctrl -lx column 3 is "<res_name>.<res_class>"; FreeRDP RAIL windows use
    # res_name "RAIL" and res_class == the /wm-class token (our app_name slug).
    target = f"RAIL.{wm_class}"
    for _ in range(12):  # ~10s at 0.8s cadence -- covers late map + re-stamp
        try:
            out = subprocess.run(
                [wmctrl, "-lx"], capture_output=True, text=True, timeout=4, check=False
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return
        for line in out.splitlines():
            parts = line.split(None, 4)  # id, desktop, wm_class, host, title
            if len(parts) >= 3 and parts[2] == target:
                try:
                    subprocess.run(
                        [wmctrl, "-i", "-r", parts[0], "-b", "remove,skip_taskbar,skip_pager"],
                        timeout=4,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    return
        time.sleep(0.8)


def _window_icon_cardinals(icon_path: str) -> list[int] | None:
    """Decode an icon file into the ``_NET_WM_ICON`` layout ``[w, h, ARGB...]``.

    Uses Qt (already an optional GUI dependency) to read PNG/SVG. Best-effort:
    returns ``None`` when Qt is missing, the file can't be read, or the icon is
    absurdly large. ``0xAARRGGBB`` pixels are exactly what ``_NET_WM_ICON`` wants.
    """
    try:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QImage
    except Exception:  # noqa: BLE001 -- Qt optional; icon injection is best-effort
        return None
    try:
        img = QImage(icon_path)
        if img.isNull():
            return None
        img = img.convertToFormat(QImage.Format.Format_ARGB32)
        w, h = img.width(), img.height()
        if w <= 0 or h <= 0 or w * h > 256 * 256:
            return None
        data = [w, h]
        for y in range(h):
            for x in range(w):
                data.append(img.pixel(x, y) & 0xFFFFFFFF)
        return data
    except Exception:  # noqa: BLE001
        return None


def _set_net_wm_icon(win_id: int, cardinals: list[int]) -> bool:
    """Set ``_NET_WM_ICON`` on an X11 window via libX11 (ctypes). Best-effort.

    No new dependency: libX11 is present wherever an X server / XWayland runs
    (FreeRDP is an X11 client, so it's always there for a live RAIL window).
    ``argtypes`` MUST be declared or ctypes mis-marshals the pointer args on
    64-bit and the call silently no-ops (or crashes).
    """
    import ctypes as c

    try:
        x11 = c.CDLL("libX11.so.6")
    except OSError:
        return False
    x11.XOpenDisplay.restype = c.c_void_p
    x11.XOpenDisplay.argtypes = [c.c_char_p]
    x11.XInternAtom.restype = c.c_ulong
    x11.XInternAtom.argtypes = [c.c_void_p, c.c_char_p, c.c_int]
    x11.XChangeProperty.argtypes = [
        c.c_void_p,
        c.c_ulong,
        c.c_ulong,
        c.c_ulong,
        c.c_int,
        c.c_int,
        c.c_void_p,
        c.c_int,
    ]
    x11.XFlush.argtypes = [c.c_void_p]
    x11.XCloseDisplay.argtypes = [c.c_void_p]
    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return False
    try:
        atom = x11.XInternAtom(dpy, b"_NET_WM_ICON", False)
        arr = (c.c_long * len(cardinals))(*cardinals)
        # type=XA_CARDINAL(6), format=32, mode=PropModeReplace(0)
        x11.XChangeProperty(dpy, win_id, atom, 6, 32, 0, c.cast(arr, c.c_void_p), len(cardinals))
        x11.XFlush(dpy)
    except Exception:  # noqa: BLE001
        return False
    finally:
        x11.XCloseDisplay(dpy)
    return True


def _apply_window_icon(wm_class: str, icon_path: str) -> None:
    """Best-effort: stamp the app's icon onto its RAIL window as ``_NET_WM_ICON``.

    X11 panels match a RAIL window to its ``.desktop`` (hence its icon) by
    ``res_class == StartupWMClass``. Some X11 DEs (Cinnamon, GNOME-X11) fail that
    match for FreeRDP RAIL windows -- ``res_name`` is the fixed ``"RAIL"`` and no
    ``_NET_WM_ICON`` is set -- so they fall back to FreeRDP's own icon (#702).
    Setting ``_NET_WM_ICON`` directly makes the correct icon show regardless of
    DE matching. X11 / XWayland only; a clean no-op when Qt / libX11 / wmctrl are
    absent or no window matches. FreeRDP maps the window late and may re-map, so
    retry over a short window and re-apply per new window id.
    """
    import time

    wmctrl = shutil.which("wmctrl")
    if not wmctrl or not icon_path or not Path(icon_path).exists():
        return
    cardinals = _window_icon_cardinals(icon_path)
    if not cardinals:
        return
    target = f"RAIL.{wm_class}"
    applied: set[int] = set()
    for _ in range(12):  # ~10s at 0.8s cadence -- covers a late window map
        try:
            out = subprocess.run(
                [wmctrl, "-lx"], capture_output=True, text=True, timeout=4, check=False
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return
        for line in out.splitlines():
            parts = line.split(None, 4)  # id, desktop, wm_class, host, title
            if len(parts) >= 3 and parts[2] == target:
                try:
                    win_id = int(parts[0], 16)
                except ValueError:
                    continue
                if win_id not in applied and _set_net_wm_icon(win_id, cardinals):
                    applied.add(win_id)
        time.sleep(0.8)


# _window_reaper tuning (#680): reap a RAIL session when its windows close even
# though xfreerdp stays connected (Office keeps the process + RemoteApp session
# resident after the document window closes, so `_reaper_thread`'s proc.wait()
# blocks forever and the app shows RUNNING indefinitely). Deliberately generous:
# over-waiting leaves a zombie a few seconds longer; under-waiting would kill a
# live app that briefly has no top-level window.
_WINDOW_REAP_POLL = 2.0  # seconds between wmctrl scans
_WINDOW_REAP_APPEAR_TIMEOUT = 40  # give the first RAIL window this long to map
_WINDOW_REAP_DEBOUNCE = 6.0  # windows must stay gone this long before reaping


def _count_rail_windows(
    wmctrl: str, target: str, env: Mapping[str, str] | None = None
) -> int | None:
    """Count mapped ``RAIL.<wm_class>`` windows; ``None`` when the scan failed.

    Mirrors ``_relist_uwp_taskbar``'s match: ``wmctrl -lx`` column 3 is
    ``<res_name>.<res_class>``, and FreeRDP RAIL windows use res_name ``RAIL``
    with res_class == the ``/wm-class`` token (our app_name slug). ``env``
    (#911) is the child environment for wmctrl -- the resolved X11 snapshot, so
    a reaper in a Wayland process with no DISPLAY still sees the recovered
    bridge's windows. ``None`` inherits the process environment.
    """
    try:
        proc = subprocess.run(
            [wmctrl, "-lx"], capture_output=True, text=True, timeout=4, check=False, env=env
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # Non-zero exit = scan failed (WM transitioning), not "zero windows". Return
    # None so the caller treats it as a transient failure and holds its state
    # rather than counting it as the app's windows having closed.
    if proc.returncode != 0:
        return None
    count = 0
    for line in proc.stdout.splitlines():
        parts = line.split(None, 4)  # id, desktop, wm_class, host, title
        if len(parts) >= 3 and parts[2] == target:
            count += 1
    return count


def _window_reaper(
    session: RDPSession, wm_class: str, env: Mapping[str, str] | None = None
) -> None:
    """Reap a RAIL session when its windows close, even though xfreerdp stays
    connected (#680: "app sessions never terminate after closing").

    A FreeRDP RAIL client exits only when the SERVER disconnects; Office keeps
    its process (and the RemoteApp session) resident after the document window
    is closed, so `_reaper_thread`'s `proc.wait()` never returns and the app
    lists RUNNING forever, holding a half-stuck `\\tsclient\\home` redirect.
    This watcher tracks the app's RAIL windows on the host and, once they are
    all gone, SIGTERMs the session (via `kill_session`, the same vetted PGID
    kill the GUI/tray use) -- which lets `_reaper_thread` unlink the .cproc.

    Safe-by-omission: a clean no-op when wmctrl is absent (Wayland without
    XWayland), when the scan errors, or when NO window ever maps -- it arms only
    AFTER the first window appears, so an app we never saw a window for is left
    entirely to the process-reaper (never killed early). X11 / XWayland only.
    """
    import time

    proc = session.process
    if proc is None:
        return
    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return
    # Scan the display this client actually uses, even if the user manager's
    # environment changes after launch.
    scan_env = resolve_x11_environment().env if env is None else env
    target = f"RAIL.{wm_class}"

    # Phase 1 -- arm: wait for the first window to map. If none ever appears,
    # bail (never window-reap an app we never saw a window for).
    appeared = False
    deadline = time.monotonic() + _WINDOW_REAP_APPEAR_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return  # process already exited; _reaper_thread handles cleanup
        if _count_rail_windows(wmctrl, target, scan_env):
            appeared = True
            break
        time.sleep(_WINDOW_REAP_POLL)
    if not appeared:
        return

    # Phase 2 -- watch: reap once windows stay gone for the debounce window.
    gone_since: float | None = None
    while proc.poll() is None:
        count = _count_rail_windows(wmctrl, target, scan_env)
        if count is None:
            gone_since = None  # transient scan failure -> don't treat as gone
        elif count == 0:
            now = time.monotonic()
            if gone_since is None:
                gone_since = now
            elif now - gone_since >= _WINDOW_REAP_DEBOUNCE:
                from winpodx.core.process import kill_session

                log.info(
                    "RAIL windows for %r gone %.0fs after close; reaping the stuck session",
                    session.app_name,
                    _WINDOW_REAP_DEBOUNCE,
                )
                # Guard the relaunch race: only reap if the .cproc still holds
                # THIS session's PID. If the user reopened the app meanwhile, a
                # fresh session overwrote the marker -- leave the newcomer alone.
                kill_session(session.app_name, expected_pid=proc.pid)
                return
        else:
            gone_since = None
        time.sleep(_WINDOW_REAP_POLL)


def launch_app(
    cfg: Config,
    app_executable: str | None = None,
    file_path: str | None = None,
    launch_uri: str | None = None,
    wm_class_hint: str | None = None,
    default_args: str | None = None,
    extra_args: str = "",
    app_icon: str | None = None,
    rdp_overrides: dict[str, object] | None = None,
) -> RDPSession:
    """Launch a Windows app via RDP and return the session handle.

    Pass ``launch_uri`` for UWP/MSIX apps (takes precedence over
    ``app_executable``) and ``wm_class_hint`` to override the default
    ``/wm-class`` token (needed for UWP so the Linux window doesn't
    come up labelled ``explorer``).

    ``rdp_overrides`` is the launched app's ``AppInfo.rdp_overrides`` (#692) — a
    validated ``{scale, extra_flags, multimon}`` subset that overrides the global
    ``cfg.rdp`` for this launch only. The app's ``extra_flags`` are combined with
    the caller's ``extra_args`` (app first, so a per-launch ``--extra-args`` still
    wins on FreeRDP duplicate-flag ties); ``scale`` / ``multimon`` are forwarded
    to :func:`build_rdp_command` as overrides. ``None`` / empty leaves every
    launch byte-for-byte unchanged.
    """

    # #692: fold the per-app RDP overrides in. The dict is already validated by
    # app.parse_rdp_overrides, but keep light type guards so a direct caller
    # passing a raw dict can't inject a bad type into the command builder.
    scale_override: int | None = None
    multimon_override: str | None = None
    if rdp_overrides:
        _sc = rdp_overrides.get("scale")
        if isinstance(_sc, int) and not isinstance(_sc, bool):
            scale_override = _sc
        _mm = rdp_overrides.get("multimon")
        if isinstance(_mm, str):
            multimon_override = _mm
        _ef = rdp_overrides.get("extra_flags")
        if isinstance(_ef, str) and _ef:
            # App flags first so a per-launch extra_args still wins on dup ties.
            extra_args = f"{_ef} {extra_args}".strip() if extra_args else _ef

    if launch_uri:
        hint = (wm_class_hint or "").strip().lower()
        if hint and _is_safe_wm_class(hint):
            app_name = hint
        else:
            # Derive a per-app slug so two UWP apps with invalid hints
            # don't collide on the same pid_file. If the AUMID itself
            # is malformed, build_rdp_command will reject it shortly;
            # for pid-file purposes just fall back to the bare bucket.
            aumid = launch_uri.strip()
            app_name = _uwp_fallback_wm_class(aumid) if _is_valid_aumid(aumid) else "winpodx-uwp"
    elif app_executable:
        from pathlib import PureWindowsPath

        app_name = PureWindowsPath(app_executable).stem.lower()
    else:
        app_name = "desktop"

    existing = _find_existing_session(app_name)
    if existing is not None:
        if not (file_path and app_executable):
            return _reuse_existing_session(existing)
        # #675/#680: "Open with <app>" while the app is already running. We do
        # NOT try to deliver the file into the live session anymore. The guest
        # runs multi-session RDP (fSingleSessionPerUser=0), so a transient
        # delivery connection lands in a DIFFERENT session than the visible app
        # -- the old agent/RemoteApp warm path just spun ~30s (the "crash-
        # relaunch" delay the reporter saw) before falling through to a fresh
        # spawn anyway. Go straight to a fresh RAIL window carrying the file
        # (build_rdp_command puts it in the /app cmd + redirects $HOME), which
        # also unlocks/re-logs-in the session via its credentialed connect.
        #
        # Validate the path up front so a file outside the shared $HOME / media
        # locations surfaces a visible error toast instead of a raw traceback
        # (#675 fail-loud), then fall through to the cold spawn below. A URL arg
        # (#421/#694) isn't a file path -- skip the UNC check so it isn't
        # rejected as "outside home"; build_rdp_command routes it as a URL.
        try:
            if not url_scheme_of(file_path):
                linux_to_unc(file_path, cfg.pod.home_share)
        except (ValueError, RuntimeError) as exc:
            from winpodx.desktop.notify import notify_error

            notify_error(str(exc))
            return existing
        log.info(
            "opening a fresh window for %r (warm delivery is unreliable under multi-session RDP)",
            app_name,
        )
        # fall through to the cold RAIL spawn below.

    is_remoteapp = bool(launch_uri or app_executable)
    found = _select_launch_client(cfg, is_remoteapp, multimon_override)
    kind = found[1] if found else ""
    needs_x11_helpers = is_remoteapp and kind != "sdl-wayland"
    child_env = None
    if kind == "sdl-wayland":
        child_env = {
            **os.environ,
            "SDL_VIDEODRIVER": "wayland",
            "FREERDP_RAIL_APP_ID_MAP": _wayland_rail_app_ids(),
        }
    elif is_remoteapp and kind in ("xfreerdp", "flatpak"):
        child_env = resolve_x11_environment().env
        if not child_env.get("DISPLAY"):
            raise RuntimeError(
                tr(
                    "No X11 display is available to this RemoteApp launch. On Wayland, "
                    "enable or start XWayland (built into your compositor, or "
                    "xwayland-satellite), and publish DISPLAY and any required "
                    "XAUTHORITY to the user session. WinPodX can reuse a configured "
                    "local bridge; it does not install or start one."
                )
            )

    cmd, password = build_rdp_command(
        cfg,
        app_executable=app_executable,
        file_path=file_path,
        launch_uri=launch_uri,
        wm_class_hint=wm_class_hint,
        default_args=default_args,
        extra_args=extra_args,
        scale_override=scale_override,
        multimon_override=multimon_override,
        _client=found,
        _child_env=child_env,
    )

    # #332: don't fire the RemoteApp (RAIL) connection while the guest
    # session is still at the logon / lock screen. dockur's autologon
    # session can briefly re-spawn (see rdprrap-activate.ps1), and if the
    # RAIL window is created during that transition FreeRDP paints the stale
    # logon framebuffer and never repaints the app -> "app launched but the
    # screen shows the login background", + `xf_Pointer: Invalid appWindow`
    # spam. Wait (best-effort, agent-only) until the desktop is interactive.
    if is_remoteapp and cfg.pod.backend in ("podman", "docker"):
        _wait_session_interactive(cfg, timeout=_INTERACTIVE_WAIT_TIMEOUT)

    # Same advisory `winpodx doctor` gives, surfaced where the symptom appears
    # (#785). The wait above only helps when the guest agent answers; on an old
    # FreeRDP the window can still come up blank or painted with the logon
    # screen, and users hit that long before they think to run doctor.
    if needs_x11_helpers:
        rail_warning = freerdp_rail_warning()
        if rail_warning:
            log.warning("%s", rail_warning)
            print(f"warning: {rail_warning}", file=sys.stderr)

    log.info("Launching RDP: %s", _redact_cmd_for_log(cmd))

    # Spawn detached + grab the PID lock. The reaper / UWP-relist threads start
    # only after the settle window below, so a failed spawn can be retried
    # (single-monitor, dropping /span) without the first reaper unlinking the
    # retry's PID file.
    session = _spawn_detached(RDPSession(app_name=app_name), cmd, child_env)
    if session.process is None:
        # A concurrent launch already owns this app -- return its live session.
        return session

    early = _early_exit_stderr(session)

    # Multi-monitor span rejected at pre_connect. When two host monitors run at
    # different fractional scales, the compositor's sub-pixel rounding leaves
    # their logical rectangles non-tileable (a 1 px gap/overlap at the boundary,
    # mismatched heights, per-monitor scale reported as 0), and FreeRDP's
    # /span | /multimon path refuses a layout that doesn't tile into one
    # contiguous region -- so the RemoteApp dies before opening.
    #
    # Retry once without /span | /multimon. If the host's overall X-screen
    # bounding box is known (xrandr), hand FreeRDP an explicit single
    # /size:WxH desktop covering BOTH monitors -- that skips the per-monitor
    # tiling check while still letting a RAIL window live on either monitor
    # (the coordinate space matches what xfreerdp paints into). If the extent
    # can't be read (single monitor / no xrandr), fall back to the plain
    # single-monitor desktop.
    if (
        early is not None
        and _MULTIMON_PRECONNECT_RE.search(early)
        and any(flag in ("/span", "/multimon") for flag in cmd)
    ):
        from winpodx.display.layout import detect_x_screen_extent

        session.pid_file.unlink(missing_ok=True)
        cmd = [flag for flag in cmd if flag not in ("/span", "/multimon")]
        # Probe the X-screen extent with the SAME resolved environment the
        # client runs with (#911): xrandr must see the display xfreerdp will
        # use, and a Wayland launcher must not mutate os.environ to get there.
        extent = detect_x_screen_extent(environ=child_env) if kind != "sdl-wayland" else None
        if extent is not None and not any(f.startswith("/size:") for f in cmd):
            width, height = extent
            cmd.append(f"/size:{width}x{height}")
            log.warning(
                "FreeRDP pre_connect rejected the multi-monitor span (mixed "
                "DPI / fractional scaling makes the layout non-tileable); "
                "retrying with an explicit %dx%d desktop spanning both monitors.",
                width,
                height,
            )
        elif kind == "sdl-wayland":
            log.warning("FreeRDP rejected /multimon; retrying with SDL's automatic layout.")
        else:
            log.warning(
                "FreeRDP pre_connect rejected the multi-monitor span (host "
                "monitor layout -- likely mixed DPI / fractional scaling); "
                "retrying single-monitor. Set cfg.rdp.multimon='off' to skip "
                "the span."
            )
        log.info("Relaunching RDP: %s", _redact_cmd_for_log(cmd))
        session = _spawn_detached(RDPSession(app_name=app_name), cmd, child_env)
        if session.process is None:
            return session
        early = _early_exit_stderr(session)

    if early is not None:
        session.pid_file.unlink(missing_ok=True)
        rc = session.process.returncode if session.process else "?"
        raise RuntimeError(f"FreeRDP exited immediately with rc={rc}. Stderr:\n{early}")

    # Survived the settle window -- now own the lifecycle. Reaper cleans up the
    # PID file on exit; the UWP re-list pushes RAIL frames (owned by
    # ApplicationFrameHost, marked SKIP_TASKBAR/SKIP_PAGER) back onto the Linux
    # taskbar. app_name == the /wm-class token for UWP.
    threading.Thread(target=_reaper_thread, args=(session,), daemon=True).start()
    # #680: reap the session when its RAIL windows close even if xfreerdp stays
    # connected (Office keeps its process resident, so the process-reaper never
    # fires). RemoteApp only -- a full desktop session has no RAIL.<wm_class>
    # window and must never be reaped on window-absence.
    if needs_x11_helpers:
        threading.Thread(
            target=_window_reaper,
            args=(session, session.app_name, child_env),
            daemon=True,
        ).start()
    # #472 / #702: post-launch window setup -- clear a UWP window's SKIP_TASKBAR
    # and stamp the app's icon as _NET_WM_ICON -- runs in a DETACHED helper
    # process, not a daemon thread. An app launched from its .desktop entry is a
    # short-lived `winpodx app run` that exits before the RAIL window maps, which
    # would kill a daemon thread (that's why #680's reaper moved to the tray).
    # The helper outlives us and does both jobs. RemoteApp only (a full desktop
    # has no RAIL.<wm_class> window to touch).
    if needs_x11_helpers:
        setup_args = [sys.executable, "-m", "winpodx.desktop.window_setup", session.app_name]
        if app_icon:
            setup_args += ["--icon", app_icon]
        if launch_uri is not None:
            setup_args += ["--uwp"]
        # Route the helper's output into our log rather than DEVNULL: when the
        # icon injection does not take, there was previously nothing at all to
        # look at, which is how #702 stayed undiagnosable across two releases.
        # A separate thread drains it so the short-lived launcher can still
        # exit immediately. The helper runs the ctypes X11 icon work in its own
        # process, so hand it the resolved X11 environment (#911) instead of
        # relying on (or mutating) the launcher's environment.
        try:
            helper = subprocess.Popen(
                setup_args,
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=child_env,
            )
        except OSError as e:
            log.debug("window_setup helper spawn failed: %s", e)
        else:
            threading.Thread(target=_drain_window_setup_log, args=(helper,), daemon=True).start()

    return session


def launch_desktop(cfg: Config, *, extra_args: str = "") -> RDPSession:
    """Launch a full Windows desktop RDP session (no RemoteApp)."""
    return launch_app(cfg, app_executable=None, file_path=None, extra_args=extra_args)


def linux_to_unc(path: str, home_share: str = "") -> str:
    """Convert a Linux file path to a Windows UNC path via tsclient.

    ``home_share`` (#758): when non-empty, the guest's ``\\tsclient\\home``
    maps to this directory instead of ``$HOME`` (see ``cfg.pod.home_share``),
    so ONLY files under it are reachable through the share. A path outside the
    shared directory can't be opened via ``\\tsclient\\home`` and raises
    ``ValueError`` (callers surface a friendly "outside shared locations"
    error and fall back rather than emit a broken UNC). Empty (default) keeps
    the whole ``$HOME`` shared — byte-for-byte the historical behaviour.
    """
    # A launcher / desktop portal may hand us a ``file://`` URI instead of a
    # bare path (some file managers do this even for a ``%f`` field); decode it
    # to a plain path first, else the "file:" prefix makes it non-absolute and
    # cwd gets prepended into a bogus UNC (#675 defence-in-depth).
    if path.startswith("file://"):
        from urllib.parse import unquote, urlparse

        path = unquote(urlparse(path).path)
    # Normalise lexically (expanduser + absolutise + collapse '.' / '..') but do
    # NOT resolve() the file: following its own symlinks turns a file the user
    # deliberately placed under $HOME via a symlinked subdir (e.g.
    # ~/Documents -> /mnt/store) into an out-of-home path and wrongly rejects it
    # (#547). FreeRDP serves $HOME and traverses symlinks within it, so the
    # guest reaches \\tsclient\home\<link>\file whatever the link points at.
    # '..' is still collapsed lexically, so ../../etc/passwd cannot escape $HOME.
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    p = Path(os.path.normpath(p))
    posix_str = str(p)
    if _INVALID_WIN_CHARS & set(posix_str):
        raise ValueError(f"Path contains characters invalid for Windows: {posix_str}")

    sep = "\\"
    # The effective \\tsclient\home root: cfg.pod.home_share when set (#758),
    # else the whole $HOME. When a subset is shared, only files UNDER that
    # directory are reachable from the guest — anything else falls through to
    # the media check and then the "outside shared locations" raise below.
    if home_share.strip():
        share_root = Path(home_share).expanduser()
        home_roots = {share_root, share_root.resolve()}
    else:
        home_roots = {Path.home(), Path.home().resolve()}
    # Compare against the share root both as-is and resolved: on Fedora Atomic
    # /home is a symlink to /var/home, so the file may arrive as /var/home/me/...
    # while Path.home() stays /home/me (#418). Resolving only the root *prefix*
    # (not the file) keeps that fix without re-introducing the #547
    # content-symlink rejection.
    for home in home_roots:
        try:
            relative = p.relative_to(home)
            win_path = str(relative).replace("/", sep)
            return f"\\\\tsclient\\home\\{win_path}"
        except ValueError:
            continue

    # Media share mounted as \\tsclient\media (same dual-prefix handling).
    media_base = _find_media_base()
    if media_base is not None:
        for mb in {media_base, media_base.resolve()}:
            try:
                relative = p.relative_to(mb)
                win_path = str(relative).replace("/", sep)
                return f"\\\\tsclient\\media\\{win_path}"
            except ValueError:
                continue

    share_desc = f"home_share={home_share}" if home_share.strip() else f"home={Path.home()}"
    raise ValueError(
        f"Path is outside shared locations ({share_desc}"
        f"{', media=' + str(media_base) if media_base else ''}): {posix_str}. "
        "Move the file under your shared directory or a mounted media volume."
    )
