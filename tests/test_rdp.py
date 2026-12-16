# SPDX-License-Identifier: MIT
"""Tests for RDP session management."""

from __future__ import annotations

import socket
from subprocess import CompletedProcess

import pytest

from winpodx.core.config import Config
from winpodx.core.rdp import _auto_kbd_flag, build_rdp_command, linux_to_unc


def test_linux_to_unc_home(monkeypatch, tmp_path):
    monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path))
    doc = tmp_path / "Documents" / "test.docx"
    doc.parent.mkdir()
    doc.touch()
    result = linux_to_unc(str(doc))
    assert result == "\\\\tsclient\\home\\Documents\\test.docx"


def test_linux_to_unc_outside_home_raises(monkeypatch, tmp_path):
    # Paths outside $HOME and any media share must raise.
    monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path / "home"))
    monkeypatch.setattr("winpodx.core.rdp._find_media_base", lambda: None)
    with pytest.raises(ValueError, match="outside shared locations"):
        linux_to_unc("/tmp/test.txt")


def test_linux_to_unc_media_path(monkeypatch, tmp_path):
    media = tmp_path / "run_media" / "user"
    media.mkdir(parents=True)
    usb_file = media / "USB" / "report.docx"
    usb_file.parent.mkdir()
    usb_file.touch()

    monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path / "home"))
    monkeypatch.setattr("winpodx.core.rdp._find_media_base", lambda: media)

    result = linux_to_unc(str(usb_file))
    assert result == "\\\\tsclient\\media\\USB\\report.docx"


def test_linux_to_unc_home_share_maps_relative_to_shared_dir(tmp_path):
    # #758: with home_share set, \\tsclient\home maps to that directory, so a
    # file under it converts relative to the share root (NOT $HOME).
    share = tmp_path / "WinShare"
    doc = share / "Docs" / "report.docx"
    doc.parent.mkdir(parents=True)
    doc.touch()
    result = linux_to_unc(str(doc), str(share))
    assert result == "\\\\tsclient\\home\\Docs\\report.docx"


def test_linux_to_unc_home_share_file_outside_share_raises(monkeypatch, tmp_path):
    # #758: a file NOT under home_share can't be reached via \\tsclient\home;
    # it must raise (caller falls back / surfaces an error) rather than emit a
    # broken UNC. Even a file under the *real* $HOME is rejected once a narrower
    # share is configured.
    monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr("winpodx.core.rdp._find_media_base", lambda: None)
    share = tmp_path / "WinShare"
    share.mkdir()
    outside = tmp_path / "Secrets" / "id_rsa"
    outside.parent.mkdir()
    outside.touch()
    with pytest.raises(ValueError, match="outside shared locations"):
        linux_to_unc(str(outside), str(share))


def test_find_media_base_prefers_user_then_persistent_parent(monkeypatch):
    # A live media parent is preferred over the placeholder so a USB inserted
    # AFTER the session starts shows on refresh. Per-user dir wins; the
    # persistent parent is the fallback for the not-mounted-yet-at-launch case.
    from winpodx.core import rdp

    monkeypatch.setenv("USER", "alice")
    present: set[str] = set()
    monkeypatch.setattr(rdp.Path, "is_dir", lambda self: str(self) in present)

    # Nothing mounted, no media subsystem dir -> None (caller uses placeholder).
    assert rdp._find_media_base() is None

    # USB inserted while no per-user dir existed yet: the persistent parent
    # exists, so we redirect it (USB shows at \\media\alice\<LABEL> on F5).
    present.add("/run/media")
    assert str(rdp._find_media_base()) == "/run/media"

    # Once udisks has made the per-user dir, prefer it (\\media\<LABEL>).
    present.add("/run/media/alice")
    assert str(rdp._find_media_base()) == "/run/media/alice"


def test_launch_app_remoteapp_without_display_raises(monkeypatch, tmp_path):
    # No $DISPLAY and no configured bridge -> xfreerdp would die post-detach;
    # launch_app must refuse with an actionable error instead.
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("/usr/bin/xfreerdp", "xfreerdp"))
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.core.process.runtime_dir", lambda: tmp_path)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)

    # A real launch has credentials; set them so we reach the display/XWayland
    # guard rather than the empty-credential guards (#569).
    cfg = Config()
    cfg.rdp.user = "TestUser"
    cfg.rdp.password = "secret"
    with pytest.raises(RuntimeError, match="XWayland"):
        rdp_mod.launch_app(cfg, app_executable="notepad.exe")


@pytest.mark.parametrize("version", [(2, 11, 7), None])
def test_manual_version_probe_uses_recovered_x11_environment(monkeypatch, tmp_path, version):
    from winpodx.core import rdp
    from winpodx.display.x11 import X11Environment

    command = "/usr/bin/flatpak run --command=xfreerdp com.freerdp.FreeRDP"
    child_env = {"DISPLAY": ":91", "XAUTHORITY": "/tmp/recovered-xauthority"}
    calls = []
    spawned = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        if version:
            return CompletedProcess(argv, 0, "FreeRDP version 2.11.7", "")
        return CompletedProcess(argv, 1, "", "no version available")

    monkeypatch.setattr(rdp, "find_freerdp", lambda **kw: (command, "flatpak"))
    monkeypatch.setattr(rdp, "resolve_x11_environment", lambda: X11Environment(env=child_env))
    monkeypatch.setattr(rdp, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(rdp.subprocess, "run", run)

    def spawn(session, cmd, env):
        spawned.append((cmd, env))
        return session

    monkeypatch.setattr(rdp, "_spawn_detached", spawn)
    cfg = Config()
    cfg.pod.backend = "manual"
    cfg.rdp.user, cfg.rdp.password = "User", "test"

    if version is None:
        with pytest.raises(RuntimeError, match="Cannot determine the FreeRDP version") as exc:
            rdp.launch_app(cfg, app_executable="notepad.exe")
        assert command + " --version" in str(exc.value)
        assert not spawned
    else:
        rdp.launch_app(cfg, app_executable="notepad.exe")
        [(cmd, env)] = spawned
        assert "/app:notepad.exe" in cmd
        assert "/app-name:notepad" in cmd
        assert "-sec-rdp" in cmd
        assert not any(arg.startswith("/sec:") for arg in cmd)
        assert env == child_env
    assert calls == [(command.split() + ["--version"], child_env)]


def test_launch_app_flatpak_remoteapp_without_display_refuses(monkeypatch, tmp_path):
    # Same display contract for the Flatpak client (#911): it forces
    # --command=xfreerdp (RAIL), so a RemoteApp launch with no display and no
    # bridge is refused up front -- not left to die inside the sandbox.
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("/usr/bin/flatpak", "flatpak"))
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.core.process.runtime_dir", lambda: tmp_path)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setattr("winpodx.display.x11._user_session_display", lambda _env: {})

    cfg = Config()
    cfg.rdp.user = "TestUser"
    cfg.rdp.password = "secret"
    with pytest.raises(RuntimeError, match="XWayland"):
        rdp_mod.launch_app(cfg, app_executable="notepad.exe")


def test_build_rdp_command_empty_user_raises_clear_error(monkeypatch):
    # #569: an empty username made xfreerdp fall back to an interactive prompt
    # that died with "Inappropriate ioctl for device" under a GUI launch. Fail
    # fast with an actionable message instead.
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"))
    cfg = Config()
    cfg.rdp.user = ""
    with pytest.raises(RuntimeError, match="credentials are not configured"):
        rdp_mod.build_rdp_command(cfg)


def test_build_rdp_command_empty_password_and_no_askpass_raises_clear_error(monkeypatch):
    # Empty password with no askpass makes xfreerdp prompt interactively, which
    # dies under a GUI launch with the same "Inappropriate ioctl for device" /
    # ERRCONNECT_CONNECT_CANCELLED error as an empty username.
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"))
    cfg = Config()
    cfg.rdp.user = "TestUser"
    cfg.rdp.password = ""
    cfg.rdp.askpass = ""
    with pytest.raises(RuntimeError, match="password is not configured"):
        rdp_mod.build_rdp_command(cfg)


def test_find_freerdp_returns_tuple_or_none():
    from winpodx.core.rdp import find_freerdp

    result = find_freerdp()
    assert result is None or (isinstance(result, tuple) and len(result) == 2)


def _patch_freerdp_probes(monkeypatch, *, native, flatpak):
    """Stub the native + Flatpak FreeRDP probes independently."""
    import winpodx.core.rdp as rdp_mod

    rdp_mod._FREERDP_CACHE.clear()
    monkeypatch.setattr(
        rdp_mod,
        "_find_native_freerdp",
        lambda: ("/usr/bin/xfreerdp3", "xfreerdp") if native else None,
    )
    monkeypatch.setattr(
        rdp_mod,
        "_find_flatpak_freerdp",
        lambda: ("flatpak run com.freerdp.FreeRDP", "flatpak") if flatpak else None,
    )


def test_find_freerdp_auto_prefers_flatpak_when_both_present(monkeypatch):
    # The Flatpak ships a self-contained FreeRDP 3+ (no host package skew) and
    # its RAIL multi-display rough edges are handled by cfg.rdp.multimon=span,
    # so auto prefers the Flatpak when both are installed.
    from winpodx.core.rdp import find_freerdp

    _patch_freerdp_probes(monkeypatch, native=True, flatpak=True)
    assert find_freerdp("auto") == ("flatpak run com.freerdp.FreeRDP", "flatpak")


def test_find_freerdp_auto_falls_back_to_native(monkeypatch):
    # No Flatpak -> the native client is the fallback under auto.
    from winpodx.core.rdp import find_freerdp

    _patch_freerdp_probes(monkeypatch, native=True, flatpak=False)
    assert find_freerdp("auto") == ("/usr/bin/xfreerdp3", "xfreerdp")


def test_find_freerdp_auto_uses_flatpak_when_only_flatpak(monkeypatch):
    # Only the Flatpak present -> auto uses it.
    from winpodx.core.rdp import find_freerdp

    _patch_freerdp_probes(monkeypatch, native=False, flatpak=True)
    assert find_freerdp("auto") == ("flatpak run com.freerdp.FreeRDP", "flatpak")


def test_find_freerdp_native_prefers_native(monkeypatch):
    from winpodx.core.rdp import find_freerdp

    _patch_freerdp_probes(monkeypatch, native=True, flatpak=True)
    assert find_freerdp("native") == ("/usr/bin/xfreerdp3", "xfreerdp")


def test_find_freerdp_native_falls_back_to_flatpak(monkeypatch):
    from winpodx.core.rdp import find_freerdp

    _patch_freerdp_probes(monkeypatch, native=False, flatpak=True)
    assert find_freerdp("native") == ("flatpak run com.freerdp.FreeRDP", "flatpak")


def test_find_freerdp_flatpak_forced(monkeypatch):
    from winpodx.core.rdp import find_freerdp

    _patch_freerdp_probes(monkeypatch, native=True, flatpak=True)
    assert find_freerdp("flatpak") == ("flatpak run com.freerdp.FreeRDP", "flatpak")


def test_flatpak_invocation_forces_xfreerdp_and_grants_perms():
    # The Flatpak default command is the SDL client (no RAIL) -> a RemoteApp
    # launch would open the full desktop. We must force xfreerdp and open the
    # sandbox holes winpodx's RDP flags need.
    from winpodx.core.rdp import _FLATPAK_FREERDP_CMD

    assert _FLATPAK_FREERDP_CMD.startswith("flatpak run ")
    assert "--command=xfreerdp" in _FLATPAK_FREERDP_CMD  # RAIL-capable client
    assert _FLATPAK_FREERDP_CMD.endswith(" com.freerdp.FreeRDP")  # app id last
    for perm in (
        "--share=network",  # /v: localhost RDP
        "--socket=x11",  # RAIL + clipboard
        "--socket=wayland",
        "--socket=pulseaudio",  # /sound
        "--socket=cups",  # /printer
        "--filesystem=home",  # \\tsclient\home + drive redirect
        "--filesystem=/run/media",  # \\tsclient\media (USB)
    ):
        assert perm in _FLATPAK_FREERDP_CMD, f"missing sandbox permission: {perm}"


def test_find_existing_session_rejects_non_freerdp_pid(tmp_path, monkeypatch):
    # A non-freerdp process with 'winpodx' in its cmdline must not look like a live RDP session.
    import shutil
    import subprocess

    from winpodx.core.rdp import _find_existing_session

    monkeypatch.setattr("winpodx.core.rdp.runtime_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.core.process.runtime_dir", lambda: tmp_path)

    sleep = shutil.which("sleep")
    if sleep is None:  # pragma: no cover
        pytest.skip("sleep not available")

    # Any live process whose argv[0] is not a FreeRDP binary must be rejected
    # and its stale .cproc marker reaped (PID-reuse guard).
    child = subprocess.Popen([sleep, "30"])  # noqa: S603
    try:
        pidfile = tmp_path / "notepad.cproc"
        pidfile.write_text(str(child.pid))

        result = _find_existing_session("notepad")
        assert result is None, "must not resurrect a non-freerdp PID"
        assert not pidfile.exists(), "stale cproc marker must be cleaned"
    finally:
        child.kill()
        child.wait(timeout=5)


def test_find_existing_session_cleans_dead_pid(tmp_path, monkeypatch):
    from winpodx.core.rdp import _find_existing_session

    monkeypatch.setattr("winpodx.core.rdp.runtime_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.core.process.runtime_dir", lambda: tmp_path)

    pidfile = tmp_path / "notepad.cproc"
    pidfile.write_text("99999999")  # almost certainly dead

    assert _find_existing_session("notepad") is None
    assert not pidfile.exists()


def test_is_freerdp_pid_helper_accepts_freerdp_only():
    from winpodx.core import process as proc_mod

    assert proc_mod.is_freerdp_pid(99999999) is False

    from unittest.mock import patch

    class _FakeCmdline:
        def __init__(self, content: bytes) -> None:
            self._content = content

        def read_bytes(self) -> bytes:
            return self._content

    def fake_path_factory(content: bytes):
        return lambda _p: _FakeCmdline(content)

    with (
        patch("winpodx.core.process.os.kill", return_value=None),
        patch(
            "winpodx.core.process.Path",
            side_effect=fake_path_factory(b"/usr/bin/winpodx\0app\0list\0"),
        ),
    ):
        assert proc_mod.is_freerdp_pid(12345) is False

    with (
        patch("winpodx.core.process.os.kill", return_value=None),
        patch(
            "winpodx.core.process.Path",
            side_effect=fake_path_factory(b"/usr/bin/xfreerdp3\0/v:127.0.0.1\0"),
        ),
    ):
        assert proc_mod.is_freerdp_pid(12345) is True


# --- #833: Win32 file opens route through wscript.exe + launch_file.vbs ---
# The guest wrapper polls for the file, then launches the real target with it.
# Both the target exe and the UNC are Base64(UTF-8) so spaces/commas survive
# byte-exact (a raw UNC would be split by FreeRDP's /app: sub-key parser).
_LAUNCH_FILE_VBS = "C:\\Users\\Public\\winpodx\\launchers\\launch_file.vbs"


def _wrapper_payload(arg: str) -> str:
    # Everything after the launcher path, tolerating an optional wrapping quote.
    return arg.split(_LAUNCH_FILE_VBS, 1)[1].strip().strip('"')


def _decode_file_wrapper(cmd: list[str], *, major: int) -> tuple[str, str, str]:
    """Return (name_token, target_exe, unc_path) for a wrapped file-open cmd."""
    import base64

    app_args = [c for c in cmd if c.startswith(("/app:", "/app-cmd:"))]
    if major >= 3:
        arg = next((c for c in cmd if c.startswith("/app:program:wscript.exe,name:")), None)
        assert arg is not None and _LAUNCH_FILE_VBS in arg, (
            f"expected combined wscript launch_file wrapper, got {app_args}"
        )
        name = arg.split(",cmd:", 1)[0].removeprefix("/app:program:wscript.exe,name:")
    else:
        arg = next((c for c in cmd if c.startswith("/app-cmd:")), None)
        assert arg is not None and _LAUNCH_FILE_VBS in arg, (
            f"expected separate wscript launch_file flags, got {app_args}"
        )
        name = next(c for c in cmd if c.startswith("/app-name:")).split(":", 1)[1]
    target_tok, path_tok = _wrapper_payload(arg).split(" ")
    return (
        name,
        base64.b64decode(target_tok).decode("utf-8"),
        base64.b64decode(path_tok).decode("utf-8"),
    )


# build_rdp_command tests


@pytest.fixture
def known_freerdp_version(monkeypatch):
    monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda _client, **kw: (3, 33, 1))


@pytest.mark.usefixtures("known_freerdp_version")
class TestBuildRdpCommand:
    @pytest.fixture()
    def cfg(self):
        c = Config()
        c.rdp.ip = "127.0.0.1"
        c.rdp.port = 3390
        c.rdp.user = "TestUser"
        c.rdp.password = "secret"
        c.rdp.scale = 100
        c.rdp.dpi = 0
        c.rdp.extra_flags = ""
        c.pod.backend = "manual"
        return c

    def test_raises_without_freerdp(self, cfg, monkeypatch):
        monkeypatch.setattr("winpodx.core.rdp.find_freerdp", lambda *a, **k: None)
        with pytest.raises(RuntimeError, match="FreeRDP 3\\+ not found"):
            build_rdp_command(cfg)

    def test_basic_command_structure(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cmd, password = build_rdp_command(cfg)
        assert password == ""  # password embedded in /p: flag
        assert any(c.startswith("/p:") for c in cmd)
        assert "/v:127.0.0.1:3390" in cmd
        assert "/u:TestUser" in cmd
        assert "/cert:ignore" in cmd
        assert "/scale:100" in cmd
        assert "/from-stdin:force" not in cmd

    def test_remote_ip_uses_tofu(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.ip = "192.168.1.100"
        cmd, _ = build_rdp_command(cfg)
        assert "/cert:tofu" in cmd
        assert "/cert:ignore" not in cmd

    def test_app_executable_freerdp3_uses_combined_syntax(self, cfg, monkeypatch):
        """On FreeRDP 3, Win32 RemoteApp must use the combined
        ``/app:program:X,name:Y[,cmd:Z]`` syntax. FreeRDP 3 parses
        ``/app:`` as ``<key>:<value>,...`` so bare ``/app:PATH`` is
        rejected with "Unexpected keyword" at the path's drive prefix.
        Regression test for the smoke failure on Tumbleweed FreeRDP
        3.24.1 (2026-05-14)."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (3, 0, 0))
        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        assert "/app:program:notepad.exe,name:notepad" in cmd
        # Separate /app-name: / /app-cmd: flags MUST NOT appear — they
        # double up with the combined form's name: / cmd: sub-keys.
        assert not any(c.startswith("/app-name:") for c in cmd)
        assert not any(c.startswith("/app-cmd:") for c in cmd)

    def test_app_executable_freerdp2_uses_separate_flags(self, cfg, monkeypatch):
        """On FreeRDP 2, Win32 RemoteApp must use the separate
        ``/app:PATH`` + ``/app-name:NAME`` + ``/app-cmd:CMD`` flag
        form. FreeRDP 2 parses the combined ``program:X,name:Y,cmd:Z``
        string as the literal program path and falls back to the
        Microsoft Store handler (#158, reported by @poetman)."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (2, 0, 0))
        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        assert "/app:notepad.exe" in cmd
        assert any(c.startswith("/app-name:") for c in cmd)
        # Combined form must NOT appear on FreeRDP 2.
        assert not any(c.startswith("/app:program:") for c in cmd)

    def test_app_cmd_freerdp3_inlined_into_app_arg(self, cfg, monkeypatch):
        """FreeRDP 3 combined form bundles ``cmd:`` into the same
        ``/app:`` arg, with comma-to-space sanitisation."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (3, 0, 0))
        cmd, _ = build_rdp_command(
            cfg,
            app_executable="explorer.exe",
            default_args="shell:Desktop",
        )
        assert any(",cmd:shell:Desktop" in c for c in cmd)
        assert not any(c.startswith("/app-cmd:") for c in cmd)

    def test_app_cmd_freerdp2_uses_separate_flag(self, cfg, monkeypatch):
        """FreeRDP 2 puts ``default_args`` on its own ``/app-cmd:``
        flag — commas inside the value are safe because each flag is
        its own argv entry."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (2, 0, 0))
        cmd, _ = build_rdp_command(
            cfg,
            app_executable="explorer.exe",
            default_args="shell:Desktop",
        )
        assert "/app-cmd:shell:Desktop" in cmd

    def test_file_open_freerdp3_routes_win32_through_launch_file_vbs(
        self, cfg, monkeypatch, tmp_path
    ):
        # #833: a Win32 file open goes through wscript.exe + launch_file.vbs
        # instead of the app's own cmd:. Target exe and UNC are Base64(UTF-8),
        # so a space AND a comma survive byte-exact (a raw UNC would be torn
        # apart by FreeRDP 3's /app: sub-key comma parser).
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (3, 0, 0))
        monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path))
        f = tmp_path / "BRMP, Rawa" / "01 KK.xlsx"
        f.parent.mkdir(parents=True)
        f.touch()

        cmd, _ = build_rdp_command(cfg, app_executable="excel.exe", file_path=str(f))

        name, target, unc = _decode_file_wrapper(cmd, major=3)
        assert name == "excel"
        assert target == "excel.exe"
        assert unc == "\\\\tsclient\\home\\BRMP, Rawa\\01 KK.xlsx"
        assert "/wm-class:excel" in cmd
        assert not any("tsclient" in c for c in cmd)

    def test_file_open_freerdp2_routes_win32_through_launch_file_vbs(
        self, cfg, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (2, 0, 0))
        monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path))
        f = tmp_path / "BRMP, Rawa" / "01 KK.xlsx"
        f.parent.mkdir(parents=True)
        f.touch()

        cmd, _ = build_rdp_command(cfg, app_executable="excel.exe", file_path=str(f))

        assert "/app:wscript.exe" in cmd
        assert "/app-name:excel" in cmd
        name, target, unc = _decode_file_wrapper(cmd, major=2)
        assert name == "excel"
        assert target == "excel.exe"
        assert unc == "\\\\tsclient\\home\\BRMP, Rawa\\01 KK.xlsx"
        assert "/wm-class:excel" in cmd
        assert not any(c.startswith("/app:program:") for c in cmd)
        assert not any("tsclient" in c for c in cmd)

    def test_file_wrapper_keeps_exe_commas_and_path_spaces_byte_exact(
        self, cfg, monkeypatch, tmp_path
    ):
        # #833: the old combined form space-replaced commas in the program path
        # (FreeRDP 3 /app: splits on commas). Base64 lets a comma and a space
        # through both the target exe and the UNC untouched.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (3, 0, 0))
        monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path))
        f = tmp_path / "My Docs" / "final, v2.docx"
        f.parent.mkdir(parents=True)
        f.touch()
        exe = "C:\\Program Files\\Contoso, Inc\\wordpad.exe"

        cmd, _ = build_rdp_command(cfg, app_executable=exe, file_path=str(f))

        name, target, unc = _decode_file_wrapper(cmd, major=3)
        assert name == "wordpad"
        assert target == exe
        assert unc == "\\\\tsclient\\home\\My Docs\\final, v2.docx"

    @pytest.mark.parametrize("major", [3, 2])
    def test_app_only_launch_is_not_file_wrapped(self, cfg, monkeypatch, major):
        # #833 control: no file -> the plain RemoteApp form, never wscript.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr(
            "winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (major, 0, 0)
        )

        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe")

        assert not any("launch_file.vbs" in c for c in cmd)
        assert not any("wscript.exe" in c for c in cmd)
        if major >= 3:
            assert "/app:program:notepad.exe,name:notepad" in cmd
        else:
            assert "/app:notepad.exe" in cmd
            assert "/app-name:notepad" in cmd

    @pytest.mark.parametrize("major", [2, 3])
    def test_uwp_launch_is_not_file_wrapped(self, cfg, monkeypatch, major):
        # #833 control: a UWP AUMID keeps the launch_uwp.vbs wrapper; the file
        # router must not bleed into the UWP path.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr(
            "winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (major, 0, 0)
        )

        cmd, _ = build_rdp_command(cfg, launch_uri="Microsoft.WindowsCalculator_8wekyb3d8bbwe!App")

        assert any("launch_uwp.vbs" in c for c in cmd)
        assert not any("launch_file.vbs" in c for c in cmd)
        assert ("/app:wscript.exe" in cmd) == (major == 2)
        assert any(arg.startswith("/app:program:wscript.exe,") for arg in cmd) == (major == 3)

    def test_desktop_launch_is_not_file_wrapped(self, cfg, monkeypatch):
        # #833 control: the full-desktop path has no app program at all.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )

        cmd, _ = build_rdp_command(cfg)

        assert not any("launch_file.vbs" in c for c in cmd)
        assert not any("wscript.exe" in c for c in cmd)
        assert not any(c.startswith("/app") for c in cmd)

    def test_dpi_flag_when_set(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.dpi = 150
        cmd, _ = build_rdp_command(cfg)
        assert "/scale-desktop:150" in cmd

    def test_dynamic_resolution_flag(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cmd, _ = build_rdp_command(cfg)
        assert "/dynamic-resolution" in cmd

    def test_dynamic_resolution_not_in_app_launch(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cmd, _ = build_rdp_command(
            cfg,
            app_executable="explorer.exe",
            default_args="shell:Desktop",
        )
        assert any(c.startswith("/app:") for c in cmd)
        assert "/dynamic-resolution" not in cmd

    def test_remoteapp_masks_unimplemented_ime_sync_capability(self, cfg, monkeypatch):
        # #815 / FreeRDP #8126: advertising RAIL IME sync (bit 0x08) on X11
        # leaves Chinese IME candidate windows stuck after committing text.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", lambda *_a, **_kw: (3, 0, 0))
        monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: False)
        tune = "/tune:FreeRDP_RemoteApplicationSupportMask:0xf7"

        win32, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        uwp, _ = build_rdp_command(
            cfg,
            launch_uri="Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
        )
        desktop, _ = build_rdp_command(cfg)

        assert tune in win32
        assert tune in uwp
        assert tune not in desktop

    def test_span_added_to_app_launch_uniform_scale(self, cfg, monkeypatch):
        # multimon defaults to "span": with uniform monitor scales a RAIL app
        # launch spans the host monitor bounding box so a window dragged to a
        # second monitor keeps input mapping (clicks would otherwise miss).
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: False)
        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        assert "/span" in cmd
        assert "/multimon" not in cmd

    def test_span_omitted_on_mixed_scale(self, cfg, monkeypatch):
        # Different per-monitor scales -> pin to the primary monitor (no /span):
        # FreeRDP RAIL can't span mixed-scale monitors without freezing.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: True)
        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        assert "/span" not in cmd
        assert "/multimon" not in cmd

    def test_span_not_in_full_desktop_launch(self, cfg, monkeypatch):
        # The full-desktop path keeps /dynamic-resolution and must not span.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cmd, _ = build_rdp_command(cfg)
        assert "/span" not in cmd

    def test_multimon_off_omits_span(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.multimon = "off"
        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        assert "/span" not in cmd
        assert "/multimon" not in cmd

    def test_multimon_explicit_uses_multimon_flag(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.multimon = "multimon"
        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        assert "/multimon" in cmd
        assert "/span" not in cmd

    def test_dpi_flag_omitted_when_zero(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.dpi = 0
        cmd, _ = build_rdp_command(cfg)
        assert not any(c.startswith("/scale-desktop:") for c in cmd)

    def test_no_password_with_askpass_uses_askpass_not_stdin(self, cfg, monkeypatch):
        # When the config password is empty but askpass is set, the password is
        # resolved from askpass and embedded in /p:; no /from-stdin:force.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr(
            "winpodx.core.rdp._resolve_password",
            lambda _cfg: "askpass-secret",
        )
        cfg.rdp.password = ""
        cfg.rdp.askpass = "my-askpass"
        cmd, password = build_rdp_command(cfg)
        assert password == ""
        assert "/from-stdin:force" not in cmd
        assert any(c.startswith("/p:askpass-secret") for c in cmd)

    def test_domain_flag(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.domain = "WORKGROUP"
        cmd, _ = build_rdp_command(cfg)
        assert "/d:WORKGROUP" in cmd

    def test_extra_flags_filtered(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.extra_flags = "/sound:sys:alsa /exec:evil"
        cmd, _ = build_rdp_command(cfg)
        assert "/sound:sys:alsa" in cmd
        assert "/exec:evil" not in cmd

    def test_media_drive_enabled_by_default(self, cfg, monkeypatch, tmp_path):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        media_base = tmp_path / "media"
        monkeypatch.setattr("winpodx.core.rdp._media_redirect_base", lambda: media_base)

        cmd, _ = build_rdp_command(cfg)

        assert f"/drive:media,{media_base}" in cmd

    def test_media_drive_disabled_omits_share_without_resolving_base(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )

        def unexpected_media_base():
            raise AssertionError("disabled media redirection must not resolve a host path")

        monkeypatch.setattr("winpodx.core.rdp._media_redirect_base", unexpected_media_base)
        cfg.rdp.media_drive_enabled = False

        cmd, _ = build_rdp_command(cfg)

        assert not any(arg.startswith("/drive:media,") for arg in cmd)

    def test_home_share_empty_uses_home_drive(self, cfg, monkeypatch):
        # #758 default: empty home_share keeps the whole $HOME via +home-drive,
        # with NO explicit /drive:home,<path> — byte-for-byte the old behaviour.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.pod.home_share = ""
        cmd, _ = build_rdp_command(cfg)
        assert "+home-drive" in cmd
        assert not any(c.startswith("/drive:home,") for c in cmd)

    def test_home_share_set_under_home_uses_drive_home(self, cfg, monkeypatch, tmp_path):
        # #758: a set home_share maps \\tsclient\home to that dir via an
        # explicit /drive:home,<path> and drops +home-drive. Native client → no
        # sandbox → no --filesystem injection regardless of location.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path))
        share = str(tmp_path / "WinShare")
        cfg.pod.home_share = share
        cmd, _ = build_rdp_command(cfg)
        assert f"/drive:home,{share}" in cmd
        assert "+home-drive" not in cmd
        assert not any(c.startswith("--filesystem") for c in cmd)

    def test_home_share_outside_home_flatpak_adds_filesystem(self, cfg, monkeypatch):
        # #758: sharing a dir OUTSIDE $HOME via the Flatpak FreeRDP needs a
        # matching --filesystem hole or the sandbox blocks it. It must be a
        # flatpak *run* option (before the app id), not an xfreerdp arg.
        from winpodx.core.rdp import _FLATPAK_FREERDP_CMD

        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: (_FLATPAK_FREERDP_CMD, "flatpak"),
        )
        cfg.pod.home_share = "/data/windows-share"
        cmd, _ = build_rdp_command(cfg)
        assert "--filesystem=/data/windows-share" in cmd
        assert "/drive:home,/data/windows-share" in cmd
        assert cmd.index("--filesystem=/data/windows-share") < cmd.index("com.freerdp.FreeRDP")

    def test_home_share_under_home_flatpak_no_extra_filesystem(self, cfg, monkeypatch, tmp_path):
        # #758: a share UNDER $HOME is already covered by the baked-in
        # --filesystem=home, so no extra hole is punched.
        from winpodx.core.rdp import _FLATPAK_FREERDP_CMD

        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: (_FLATPAK_FREERDP_CMD, "flatpak"),
        )
        monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: tmp_path))
        cfg.pod.home_share = str(tmp_path / "Share")
        cmd, _ = build_rdp_command(cfg)
        baked_in = {
            "--filesystem=home",
            "--filesystem=/run/media",
            "--filesystem=/media",
            "--filesystem=/mnt",
        }
        extra = [c for c in cmd if c.startswith("--filesystem=") and c not in baked_in]
        assert extra == []

    def test_optional_codec_flags_rejected_as_bare(self, cfg, monkeypatch):
        """Regression for the v0.4.3 → #126 follow-up: FreeRDP 3.x flags
        of type ``COMMAND_LINE_VALUE_OPTIONAL`` (gfx-h264, rfx, nsc,
        jpeg, avc444) are NOT bare toggles. Including them in
        _BARE_FLAGS lets `--extra-args="-gfx-h264"` pass our filter only
        for FreeRDP itself to reject with "Unexpected keyword" —
        confusing stderr for the user. Reject at the filter so the
        misleading flag never reaches xfreerdp3."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.extra_flags = "-gfx-h264 +gfx-h264 -rfx +rfx -nsc +nsc -jpeg +jpeg -avc444 +avc444"
        cmd, _ = build_rdp_command(cfg)
        for bad in cfg.rdp.extra_flags.split():
            assert bad not in cmd, f"OPTIONAL-typed flag leaked through: {bad!r}"

    def test_codec_toggles_pass_filter(self, cfg, monkeypatch):
        """Genuine BOOL toggles still pass — wallpaper, themes, decorations,
        grab-*, async-*, auto-reconnect, *-cache. Without these in
        _BARE_FLAGS they were silently dropped before reaching xfreerdp3.

        (gfx-progressive / gfx-thin-client / gfx-small-cache were removed in
        #380 — they are `/gfx:` sub-options, not bare toggles; see
        ``test_gfx_suboptions_and_window_position``. The bare cache toggles
        -bitmap-cache / -offscreen-cache / -glyph-cache were likewise removed
        when #380 reopened — they are `/cache:<sub>:on|off` sub-options; see
        ``test_cache_suboptions``.)"""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        toggles = (
            "-wallpaper +wallpaper -themes +themes "
            "-decorations +decorations "
            "-grab-keyboard +grab-keyboard -grab-mouse +grab-mouse "
            "-mouse-relative +mouse-relative "
            "-async-update +async-update -async-channels +async-channels "
            "-auto-reconnect +auto-reconnect"
        )
        cfg.rdp.extra_flags = toggles
        cmd, _ = build_rdp_command(cfg)
        for toggle in toggles.split():
            assert toggle in cmd, f"toggle dropped by filter: {toggle!r}"

    def test_cache_suboptions(self, cfg, monkeypatch):
        """#380 (reopened, FreeRDP 3.26): cache toggles use `/cache:<sub>:on|off`,
        not bare `+/-{bitmap,offscreen,glyph}-cache`."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.extra_flags = (
            "/cache:bitmap:on /cache:offscreen:off /cache:glyph:on "
            "+bitmap-cache -glyph-cache"  # stale bare forms must be dropped
        )
        cmd, _ = build_rdp_command(cfg)
        assert "/cache:bitmap:on" in cmd
        assert "/cache:offscreen:off" in cmd
        assert "/cache:glyph:on" in cmd
        assert "+bitmap-cache" not in cmd
        assert "-glyph-cache" not in cmd

    def test_gfx_suboptions_and_window_position(self, cfg, monkeypatch):
        """#380 (notnotno, FreeRDP 3.26): the gfx sub-options and
        window-position use `/name:value` syntax, not bare `+/-` toggles.

        - `+gfx-progressive` etc. + `+/-window-position` must be REJECTED
          (they passed the old allowlist only for xfreerdp to reject them).
        - `/gfx:progressive:on|off`, `/gfx:thin-client:on`,
          `/gfx:small-cache:off`, and `/window-position:<x>x<y>` must PASS."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        bad = (
            "+gfx-progressive -gfx-progressive "
            "+gfx-thin-client -gfx-thin-client "
            "+gfx-small-cache -gfx-small-cache "
            "+window-position -window-position"
        )
        cfg.rdp.extra_flags = bad
        cmd, _ = build_rdp_command(cfg)
        for flag in bad.split():
            assert flag not in cmd, f"stale FreeRDP-2 flag leaked: {flag!r}"

        good = (
            "/gfx:progressive:on /gfx:thin-client:on /gfx:small-cache:off /window-position:100x200"
        )
        cfg.rdp.extra_flags = good
        cmd, _ = build_rdp_command(cfg)
        for flag in good.split():
            assert flag in cmd, f"correct FreeRDP-3 flag dropped: {flag!r}"

    def test_extra_args_kwarg_appended_after_global_extra_flags(self, cfg, monkeypatch):
        """Per-launch `extra_args` (CLI --extra-args / GUI per-launch)
        is appended AFTER `cfg.rdp.extra_flags` so per-launch overrides
        win when FreeRDP ties on duplicate flags. Uses the same
        allowlist filter so the per-launch path can't smuggle anything
        unsafe."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        # `aero` is not in the default command, so the only occurrences come
        # from global (+) then per-launch (-) — clean ordering check.
        cfg.rdp.extra_flags = "+aero"  # global says: enable
        cmd, _ = build_rdp_command(cfg, extra_args="-aero /not-a-real-flag:bad")

        # Both global and per-launch survived the filter.
        assert "+aero" in cmd
        assert "-aero" in cmd
        # Per-launch lands AFTER global; this is the override semantics
        # callers rely on.
        assert cmd.index("-aero") > cmd.index("+aero")
        # Unsafe flag in extra_args is dropped, same as via cfg.rdp.extra_flags.
        assert "/not-a-real-flag:bad" not in cmd

    def test_extra_args_empty_string_is_noop(self, cfg, monkeypatch):
        """Default (empty extra_args) must not append anything to the
        command. Guards against an accidental sentinel like `""` showing
        up as an empty-string arg in the FreeRDP command."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cmd_no_extra, _ = build_rdp_command(cfg)
        cmd_empty, _ = build_rdp_command(cfg, extra_args="")
        assert cmd_no_extra == cmd_empty
        assert "" not in cmd_empty

    def test_kbd_layout_flag_passes_filter(self, cfg, monkeypatch):
        """/kbd layout flag must survive the allowlist so users can work
        around FreeRDP's 'keycode 0x08 no rdp scancode found' warning and
        keyboard-layout mismatches (e.g. /kbd:layout:us)."""
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg.rdp.extra_flags = "/kbd:layout:us"
        cmd, _ = build_rdp_command(cfg)
        assert "/kbd:layout:us" in cmd

    # --- #692: per-app scale / multimon overrides ------------------------

    def test_scale_override_replaces_global(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: False)
        base, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        over, _ = build_rdp_command(cfg, app_executable="notepad.exe", scale_override=140)
        assert "/scale:100" in base
        assert "/scale:140" in over
        assert "/scale:100" not in over
        # ONLY the /scale token changes; every other flag is identical.
        assert [c for c in base if not c.startswith("/scale:")] == [
            c for c in over if not c.startswith("/scale:")
        ]

    def test_scale_and_multimon_none_is_byte_for_byte_unchanged(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: False)
        a, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        b, _ = build_rdp_command(
            cfg, app_executable="notepad.exe", scale_override=None, multimon_override=None
        )
        assert a == b

    def test_multimon_override_wins_over_global(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: False)
        # cfg.rdp.multimon defaults to "span".
        span, _ = build_rdp_command(cfg, app_executable="notepad.exe")
        off, _ = build_rdp_command(cfg, app_executable="notepad.exe", multimon_override="off")
        multi, _ = build_rdp_command(
            cfg, app_executable="notepad.exe", multimon_override="multimon"
        )
        assert "/span" in span
        assert "/span" not in off and "/multimon" not in off
        assert "/multimon" in multi and "/span" not in multi

    def test_app_extra_flags_reach_argv_and_win_over_global_on_dup(self, cfg, monkeypatch):
        # launch_app folds an app's extra_flags into build_rdp_command's
        # extra_args, appended AFTER the global cfg.rdp.extra_flags. On a dup
        # (-gfx vs +gfx) the later token wins on FreeRDP's tie-break, so the
        # app/per-launch flag must appear after the global one.
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: False)
        cfg.rdp.extra_flags = "+gfx"  # global
        cmd, _ = build_rdp_command(cfg, app_executable="notepad.exe", extra_args="-gfx")
        assert "+gfx" in cmd and "-gfx" in cmd
        assert cmd.index("-gfx") > cmd.index("+gfx")


class _Sentinel(Exception):
    """Stop launch_app right after build_rdp_command so nothing spawns."""


def test_launch_app_folds_rdp_overrides_into_build_command(monkeypatch, tmp_path):
    # #692: the app's rdp_overrides reach build_rdp_command — scale/multimon as
    # override params, extra_flags folded into extra_args with the app flags
    # BEFORE the caller's per-launch extra_args (so the per-launch flag wins).
    from winpodx.core import rdp as rdp_mod

    captured: dict = {}

    def fake_build(cfg, **kw):
        captured.update(kw)
        raise _Sentinel

    monkeypatch.setattr(rdp_mod, "build_rdp_command", fake_build)
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.core.process.runtime_dir", lambda: tmp_path)
    monkeypatch.setenv("DISPLAY", ":91")

    cfg = Config()
    cfg.rdp.user = "u"
    cfg.rdp.password = "p"
    cfg.pod.backend = "manual"

    with pytest.raises(_Sentinel):
        rdp_mod.launch_app(
            cfg,
            app_executable="notepad.exe",
            extra_args="+gfx",
            rdp_overrides={"scale": 140, "multimon": "off", "extra_flags": "-gfx /gdi:sw"},
        )
    assert captured["scale_override"] == 140
    assert captured["multimon_override"] == "off"
    assert captured["extra_args"] == "-gfx /gdi:sw +gfx"


def test_launch_app_no_rdp_overrides_passes_none(monkeypatch, tmp_path):
    # Without overrides, build_rdp_command gets scale/multimon None and the
    # caller's extra_args untouched — the byte-for-byte-unchanged contract.
    from winpodx.core import rdp as rdp_mod

    captured: dict = {}

    def fake_build(cfg, **kw):
        captured.update(kw)
        raise _Sentinel

    monkeypatch.setattr(rdp_mod, "build_rdp_command", fake_build)
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.core.process.runtime_dir", lambda: tmp_path)
    monkeypatch.setenv("DISPLAY", ":91")

    cfg = Config()
    cfg.rdp.user = "u"
    cfg.rdp.password = "p"
    cfg.pod.backend = "manual"

    with pytest.raises(_Sentinel):
        rdp_mod.launch_app(cfg, app_executable="notepad.exe", extra_args="+gfx")
    assert captured["scale_override"] is None
    assert captured["multimon_override"] is None
    assert captured["extra_args"] == "+gfx"


def test_linux_to_unc_home_symlink_atomic(monkeypatch, tmp_path):
    # Fedora Atomic / Silverblue / Kinoite: /home is a symlink to /var/home.
    # Path.home() stays the symlink path; the file resolves to the target.
    # Both sides must resolve so the prefix check matches (#418).
    real_home = tmp_path / "var_home" / "me"
    real_home.mkdir(parents=True)
    home_link = tmp_path / "home" / "me"
    home_link.parent.mkdir(parents=True)
    home_link.symlink_to(real_home)  # /home/me -> /var/home/me

    doc = real_home / "Desktop" / "temp.doc"
    doc.parent.mkdir()
    doc.touch()

    monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: home_link))
    monkeypatch.setattr("winpodx.core.rdp._find_media_base", lambda: None)

    # File passed through the symlinked home path, as `app run` would.
    result = linux_to_unc(str(home_link / "Desktop" / "temp.doc"))
    assert result == "\\\\tsclient\\home\\Desktop\\temp.doc"


def test_linux_to_unc_symlinked_subdir_under_home(monkeypatch, tmp_path):
    # #547: a subdir under $HOME is itself a symlink pointing out of home
    # (~/Documents -> /mnt/store/Documents). The file is still reachable as
    # \\tsclient\home\Documents\... because FreeRDP serves $HOME and follows
    # symlinks within it; resolving the file path would wrongly reject it.
    home = tmp_path / "home" / "me"
    home.mkdir(parents=True)
    external = tmp_path / "mnt" / "store" / "Documents"
    external.mkdir(parents=True)
    (home / "Documents").symlink_to(external)
    doc = external / "book.xlsx"
    doc.touch()

    monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: home))
    monkeypatch.setattr("winpodx.core.rdp._find_media_base", lambda: None)

    result = linux_to_unc(str(home / "Documents" / "book.xlsx"))
    assert result == "\\\\tsclient\\home\\Documents\\book.xlsx"


def test_linux_to_unc_dotdot_traversal_still_blocked(monkeypatch, tmp_path):
    # '..' is collapsed lexically, so a crafted path can't escape $HOME even
    # though the file itself is no longer resolve()'d (#547 fix must not weaken
    # the containment check).
    home = tmp_path / "home" / "me"
    home.mkdir(parents=True)
    monkeypatch.setattr("winpodx.core.rdp.Path.home", staticmethod(lambda: home))
    monkeypatch.setattr("winpodx.core.rdp._find_media_base", lambda: None)

    with pytest.raises(ValueError, match="outside shared locations"):
        linux_to_unc(str(home / ".." / ".." / "etc" / "passwd"))


class TestResolveWmClass:
    """resolve_wm_class() is the single source of truth shared by FreeRDP's
    /wm-class and the .desktop StartupWMClass (taskbar window matching)."""

    def test_exe_stem_default(self):
        from winpodx.core.rdp import resolve_wm_class

        assert resolve_wm_class("C:\\Program Files\\App\\notepad.exe") == "notepad"

    def test_exe_hint_overrides_stem(self):
        from winpodx.core.rdp import resolve_wm_class

        assert resolve_wm_class("C:\\x\\app.exe", "MyApp") == "myapp"

    def test_exe_unsafe_hint_falls_back_to_stem(self):
        from winpodx.core.rdp import resolve_wm_class

        # A hint with disallowed chars must not produce an unsafe token.
        assert resolve_wm_class("C:\\x\\app.exe", "bad name!@#") == "app"

    def test_uwp_uses_aumid_slug_not_exe_stem(self):
        # Regression: a UWP AUMID's exe-stem is useless ("microsoft" from
        # "Microsoft.WindowsCalculator_...!App") and never matched the
        # StartupWMClass, so Calculator showed up unmatched in the taskbar.
        from winpodx.core.rdp import _uwp_fallback_wm_class, resolve_wm_class

        aumid = "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"
        got = resolve_wm_class(None, None, aumid)
        assert got == _uwp_fallback_wm_class(aumid)
        assert got != "microsoft"
        assert got.startswith("winpodx-uwp-")

    def test_uwp_valid_hint_wins(self):
        from winpodx.core.rdp import resolve_wm_class

        aumid = "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"
        assert resolve_wm_class(None, "calc", aumid) == "calc"

    def test_desktop_startupwmclass_matches_wm_class(self):
        # The .desktop StartupWMClass must equal what FreeRDP gets, for both a
        # UWP app and a plain exe.
        from winpodx.core.app import AppInfo
        from winpodx.core.rdp import resolve_wm_class

        uwp = AppInfo(
            name="calc",
            full_name="Calculator",
            executable="Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
            launch_uri="Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
        )
        token = resolve_wm_class(uwp.executable, uwp.wm_class_hint or None, uwp.launch_uri or None)
        assert token.startswith("winpodx-uwp-")
        assert token != "microsoft"


class _FakeRun:
    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.returncode = 0


def test_relist_uwp_taskbar_clears_skip_states(monkeypatch):
    import time

    import winpodx.core.rdp as rdp

    monkeypatch.setattr(rdp.shutil, "which", lambda _name: "/usr/bin/wmctrl")
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    lx = (
        "0x0140003f  0 RAIL.winpodx-uwp-foo-bar  host Calculator\n"
        "0x02000010  0 RAIL.other-app  host Notepad\n"
    )
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        return _FakeRun(lx if cmd[1] == "-lx" else "")

    monkeypatch.setattr(rdp.subprocess, "run", fake_run)
    rdp._relist_uwp_taskbar("winpodx-uwp-foo-bar")

    removes = [c for c in calls if c[-1] == "remove,skip_taskbar,skip_pager"]
    assert removes, "expected a wmctrl remove for the matching RAIL window"
    # Only the matching window id is re-listed, never the unrelated RAIL app.
    assert all("0x0140003f" in c for c in removes)
    assert not any("0x02000010" in c for c in removes)


def test_relist_uwp_taskbar_noop_without_wmctrl(monkeypatch):
    import winpodx.core.rdp as rdp

    monkeypatch.setattr(rdp.shutil, "which", lambda _name: None)
    calls: list = []
    monkeypatch.setattr(rdp.subprocess, "run", lambda *a, **k: calls.append(a))
    rdp._relist_uwp_taskbar("winpodx-uwp-foo-bar")
    assert calls == []


class _FakeProc:
    returncode = 0

    def poll(self):
        return None  # alive


def _patch_launch_to_spawn(monkeypatch, tmp_path, cmd):
    """Stub launch_app's surroundings so it reaches the spawn/early-exit path."""
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(rdp_mod, "_find_existing_session", lambda _name: None)
    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("/usr/bin/xfreerdp", "xfreerdp"))
    monkeypatch.setattr(rdp_mod, "build_rdp_command", lambda *a, **k: (list(cmd), ""))
    monkeypatch.setattr(rdp_mod, "_reaper_thread", lambda _s: None)
    monkeypatch.setattr(rdp_mod, "_window_reaper", lambda _s, _wm, _env: None)

    spawned: list[list[str]] = []

    def fake_spawn(session, spawn_cmd, env=None):
        spawned.append(list(spawn_cmd))
        session.process = _FakeProc()
        return session

    monkeypatch.setattr(rdp_mod, "_spawn_detached", fake_spawn)
    return rdp_mod, spawned


_PRECONNECT_ERR = "ERRCONNECT_PRE_CONNECT_FAILED [0x00020001]\nfreerdp_pre_connect failed"


def test_launch_app_retries_single_monitor_on_span_preconnect_fail(monkeypatch, tmp_path):
    # A spanned launch that FreeRDP rejects at pre_connect (mixed-DPI host
    # monitors) must auto-retry once with /span dropped, and succeed. With no
    # readable X-screen extent (single monitor / no xrandr) the retry is plain
    # single-monitor -- no /size added.
    rdp_mod, spawned = _patch_launch_to_spawn(
        monkeypatch, tmp_path, ["xfreerdp", "/v:127.0.0.1", "/span", "notepad"]
    )
    monkeypatch.setattr("winpodx.display.layout.detect_x_screen_extent", lambda **_kw: None)

    seen = {"n": 0}

    def fake_early(_session, **_kw):
        seen["n"] += 1
        return _PRECONNECT_ERR if seen["n"] == 1 else None  # fail once, then OK

    monkeypatch.setattr(rdp_mod, "_early_exit_stderr", fake_early)

    cfg = Config()
    cfg.pod.backend = "manual"  # skip the interactive-session wait
    session = rdp_mod.launch_app(cfg, app_executable="notepad.exe")

    assert len(spawned) == 2
    assert "/span" in spawned[0]
    assert "/span" not in spawned[1]  # retry dropped the span
    assert not any(f.startswith("/size:") for f in spawned[1])  # no extent -> single
    assert session.process is not None


def test_launch_app_retries_geometry_size_on_span_preconnect_fail(monkeypatch, tmp_path):
    # When the X-screen extent is known, the retry hands FreeRDP an explicit
    # /size desktop spanning both monitors instead of falling to single-monitor.
    rdp_mod, spawned = _patch_launch_to_spawn(
        monkeypatch, tmp_path, ["xfreerdp", "/v:127.0.0.1", "/span", "notepad"]
    )
    monkeypatch.setattr("winpodx.display.layout.detect_x_screen_extent", lambda **_kw: (5334, 1600))

    seen = {"n": 0}

    def fake_early(_session, **_kw):
        seen["n"] += 1
        return _PRECONNECT_ERR if seen["n"] == 1 else None

    monkeypatch.setattr(rdp_mod, "_early_exit_stderr", fake_early)

    cfg = Config()
    cfg.pod.backend = "manual"
    session = rdp_mod.launch_app(cfg, app_executable="notepad.exe")

    assert len(spawned) == 2
    assert "/span" not in spawned[1]
    assert "/size:5334x1600" in spawned[1]  # explicit both-monitor desktop
    assert session.process is not None


def test_launch_app_no_retry_when_no_span(monkeypatch, tmp_path):
    # The same pre_connect failure without a span flag is a real error -- no
    # retry, raise straight away.
    rdp_mod, spawned = _patch_launch_to_spawn(
        monkeypatch, tmp_path, ["xfreerdp", "/v:127.0.0.1", "notepad"]
    )
    monkeypatch.setattr(rdp_mod, "_early_exit_stderr", lambda _s, **_k: _PRECONNECT_ERR)

    cfg = Config()
    cfg.pod.backend = "manual"
    with pytest.raises(RuntimeError, match="exited immediately"):
        rdp_mod.launch_app(cfg, app_executable="notepad.exe")

    assert len(spawned) == 1  # no retry


def test_launch_app_healthy_spawn_starts_reaper_no_retry(monkeypatch, tmp_path):
    # A clean launch (no early exit) spawns once and returns the live session.
    rdp_mod, spawned = _patch_launch_to_spawn(
        monkeypatch, tmp_path, ["xfreerdp", "/v:127.0.0.1", "/span", "notepad"]
    )
    monkeypatch.setattr(rdp_mod, "_early_exit_stderr", lambda _s, **_k: None)

    cfg = Config()
    cfg.pod.backend = "manual"
    session = rdp_mod.launch_app(cfg, app_executable="notepad.exe")

    assert len(spawned) == 1
    assert "/span" in spawned[0]
    assert session.process is not None


def test_launch_app_existing_session_with_file_spawns_fresh_window(monkeypatch, tmp_path):
    # #680/#2: opening a file while the app is already running no longer attempts
    # a (futile under multi-session, ~30s) warm delivery -- it falls straight
    # through to a fresh RAIL spawn carrying the file. Prove build_rdp_command is
    # reached rather than an early return of the existing session.
    from winpodx.core import rdp as rdp_mod
    from winpodx.core.rdp import RDPSession

    live = RDPSession(app_name="winword")
    monkeypatch.setattr(rdp_mod, "_find_existing_session", lambda _name: live)
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(rdp_mod, "linux_to_unc", lambda _p, _hs="": "\\\\tsclient\\home\\2.docx")

    class _ReachedCold(RuntimeError):
        pass

    def _boom(*a, **k):
        raise _ReachedCold()

    monkeypatch.setattr(rdp_mod, "build_rdp_command", _boom)
    monkeypatch.setenv("DISPLAY", ":91")

    cfg = Config()
    cfg.pod.backend = "manual"
    with pytest.raises(_ReachedCold):
        rdp_mod.launch_app(
            cfg,
            app_executable="C:\\WINWORD.EXE",
            file_path=str(tmp_path / "2.docx"),
        )


def test_launch_app_existing_session_without_file_returns_existing(monkeypatch, tmp_path):
    # Without a file_path (plain re-launch), the existing session is returned
    # immediately -- no fresh spawn.
    from winpodx.core import rdp as rdp_mod
    from winpodx.core.rdp import RDPSession

    live = RDPSession(app_name="winword")
    monkeypatch.setattr(rdp_mod, "_find_existing_session", lambda _name: live)
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(
        rdp_mod, "build_rdp_command", lambda *a, **k: pytest.fail("must not spawn without a file")
    )

    cfg = Config()
    cfg.pod.backend = "manual"
    result = rdp_mod.launch_app(cfg, app_executable="C:\\WINWORD.EXE", file_path=None)

    assert result is live


def test_launch_app_warm_session_unmappable_file_notifies_not_silent(monkeypatch, tmp_path):
    # #675: a dropped file outside the shared home must surface an error toast
    # (parity with the cold path) and NOT spawn a fresh window -- the warm branch
    # validates the path up front and notifies instead of falling through.
    from winpodx.core import rdp as rdp_mod
    from winpodx.core.rdp import RDPSession

    live = RDPSession(app_name="winword")
    monkeypatch.setattr(rdp_mod, "_find_existing_session", lambda _name: live)
    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)

    def _raise_value(_p, _hs=""):
        raise ValueError("Cannot open file: outside shared locations")

    monkeypatch.setattr(rdp_mod, "linux_to_unc", _raise_value)
    monkeypatch.setattr(
        rdp_mod, "build_rdp_command", lambda *a, **k: pytest.fail("should not spawn a fresh window")
    )

    notified: list[str] = []
    import winpodx.desktop.notify as notify_mod

    monkeypatch.setattr(notify_mod, "notify_error", lambda msg: notified.append(msg))

    cfg = Config()
    cfg.pod.backend = "manual"
    result = rdp_mod.launch_app(cfg, app_executable="C:\\WINWORD.EXE", file_path="/etc/passwd")

    assert result is live
    assert notified and "outside shared locations" in notified[0]


def test_launch_app_cold_path_uses_longer_interactive_timeout(monkeypatch, tmp_path):
    # #675 v2: the cold RemoteApp path waits _INTERACTIVE_WAIT_TIMEOUT (bumped
    # from 20s) for the guest session to become interactive before creating the
    # RAIL window, so a slow guest finishing autologon doesn't get a stale-logon
    # framebuffer painted over the app.
    from winpodx.core.rdp import _INTERACTIVE_WAIT_TIMEOUT

    assert _INTERACTIVE_WAIT_TIMEOUT >= 45

    rdp_mod, spawned = _patch_launch_to_spawn(
        monkeypatch, tmp_path, ["xfreerdp", "/v:127.0.0.1", "notepad"]
    )
    monkeypatch.setattr(rdp_mod, "_early_exit_stderr", lambda *a, **k: None)

    seen: list = []

    def _record_wait(cfg, *, timeout=20):
        seen.append(timeout)
        return True

    monkeypatch.setattr(rdp_mod, "_wait_session_interactive", _record_wait)

    cfg = Config()
    cfg.pod.backend = "podman"  # so the cold-path interactive wait actually fires
    rdp_mod.launch_app(cfg, app_executable="notepad.exe")

    assert seen == [_INTERACTIVE_WAIT_TIMEOUT]
    assert len(spawned) == 1


def test_spawn_detached_sets_wlog_filter_env(monkeypatch, tmp_path):
    # #680 nit: the FreeRDP subprocess runs with WLOG_FILTER raising the
    # commandline WLog tag to FATAL, silencing the cosmetic get_next_comma
    # warning at every launch -- without touching the delivered argv or the
    # process-group setup kill_session() relies on.
    from winpodx.core import rdp as rdp_mod
    from winpodx.core.rdp import RDPSession

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)

    captured: dict = {}

    class _FakeProc:
        pid = 4321

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(rdp_mod.subprocess, "Popen", fake_popen)

    session = rdp_mod._spawn_detached(RDPSession(app_name="excel"), ["xfreerdp", "/v:x"])

    assert session.process is not None
    env = captured.get("env") or {}
    assert env.get("WLOG_FILTER") == "com.winpr.commandline:FATAL"
    assert captured.get("start_new_session") is True  # PGID preserved for kill_session


def test_count_rail_windows_matches_res_class(monkeypatch):
    # #680: RAIL windows are res_name RAIL + res_class == the app_name slug, so
    # `wmctrl -lx` column 3 is "RAIL.<app>". Count only exact-class matches.
    from winpodx.core import rdp as rdp_mod

    out = (
        "0x01 0 RAIL.excel host Book1\n"
        "0x02 0 RAIL.excel host Book2\n"
        "0x03 0 RAIL.winword host Doc\n"
        "0x04 0 firefox.Firefox host web\n"
    )
    monkeypatch.setattr(
        rdp_mod.subprocess,
        "run",
        lambda *a, **k: type("R", (), {"stdout": out, "returncode": 0})(),
    )
    assert rdp_mod._count_rail_windows("wmctrl", "RAIL.excel") == 2
    assert rdp_mod._count_rail_windows("wmctrl", "RAIL.winword") == 1
    assert rdp_mod._count_rail_windows("wmctrl", "RAIL.none") == 0


def test_count_rail_windows_none_on_scan_error(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    def _boom(*a, **k):
        raise OSError("wmctrl gone")

    monkeypatch.setattr(rdp_mod.subprocess, "run", _boom)
    assert rdp_mod._count_rail_windows("wmctrl", "RAIL.excel") is None


class _AliveProc:
    pid = 4242  # the reaper passes this as expected_pid to kill_session

    def poll(self):
        return None  # never exits on its own -- the watcher must reap it


def _fast_reaper_tuning(monkeypatch, rdp_mod):
    monkeypatch.setattr(rdp_mod, "_WINDOW_REAP_POLL", 0.001)
    monkeypatch.setattr(rdp_mod, "_WINDOW_REAP_APPEAR_TIMEOUT", 0.4)
    monkeypatch.setattr(rdp_mod, "_WINDOW_REAP_DEBOUNCE", 0.005)
    monkeypatch.setattr(rdp_mod.shutil, "which", lambda _n: "/usr/bin/wmctrl")


def test_window_reaper_reaps_after_windows_close(monkeypatch):
    # A window appears (arms the watcher), then all windows close -> after the
    # debounce the session is reaped via kill_session even though the process
    # never exited on its own (#680).
    from winpodx.core import rdp as rdp_mod
    from winpodx.core.rdp import RDPSession

    _fast_reaper_tuning(monkeypatch, rdp_mod)
    # present for the first couple scans, gone forever after.
    seq = iter([1, 1])
    monkeypatch.setattr(rdp_mod, "_count_rail_windows", lambda *a: next(seq, 0))

    killed: list[str] = []
    monkeypatch.setattr(
        "winpodx.core.process.kill_session",
        lambda name, expected_pid=None: killed.append(name),
    )

    session = RDPSession(app_name="excel")
    session.process = _AliveProc()
    rdp_mod._window_reaper(session, "excel")

    assert killed == ["excel"]


def test_window_reaper_never_reaps_if_no_window_appears(monkeypatch):
    # Safe-by-omission: an app whose RAIL window never maps is left entirely to
    # the process-reaper -- the watcher must NOT kill it.
    from winpodx.core import rdp as rdp_mod
    from winpodx.core.rdp import RDPSession

    _fast_reaper_tuning(monkeypatch, rdp_mod)
    monkeypatch.setattr(rdp_mod, "_count_rail_windows", lambda *a: 0)  # never appears

    killed: list[str] = []
    monkeypatch.setattr(
        "winpodx.core.process.kill_session",
        lambda name, expected_pid=None: killed.append(name),
    )

    session = RDPSession(app_name="excel")
    session.process = _AliveProc()
    rdp_mod._window_reaper(session, "excel")

    assert killed == []


def test_window_reaper_noop_without_wmctrl(monkeypatch):
    from winpodx.core import rdp as rdp_mod
    from winpodx.core.rdp import RDPSession

    monkeypatch.setattr(rdp_mod.shutil, "which", lambda _n: None)
    scanned: list = []
    monkeypatch.setattr(rdp_mod, "_count_rail_windows", lambda *a: scanned.append(a))
    killed: list[str] = []
    monkeypatch.setattr(
        "winpodx.core.process.kill_session",
        lambda name, expected_pid=None: killed.append(name),
    )

    session = RDPSession(app_name="excel")
    session.process = _AliveProc()
    rdp_mod._window_reaper(session, "excel")

    assert scanned == [] and killed == []


def test_session_state_probe_is_session_scoped(monkeypatch):
    # #680/#5: the LOCKED probe must compare LogonUI/explorer by SessionId so a
    # lock screen in ANOTHER session (console / stale disconnected RAIL) doesn't
    # flip an interactive app session to LOCKED. Guard the exact shape of the PS.
    from winpodx.core.rdp import _SESSION_STATE_PS

    assert "SessionId" in _SESSION_STATE_PS
    assert "-notcontains" in _SESSION_STATE_PS
    # all three states still emitted
    for state in ("'READY'", "'LOCKED'", "'NOSHELL'"):
        assert state in _SESSION_STATE_PS
    # the naive machine-wide "any LogonUI -> LOCKED" form is gone
    assert "if (Get-Process LogonUI" not in _SESSION_STATE_PS


def _url_cfg() -> Config:
    cfg = Config()
    cfg.rdp.user = "u"
    cfg.rdp.password = "p"
    return cfg


def _build_url(monkeypatch, file_path: str, *, major: int = 3):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"))
    monkeypatch.setattr(rdp_mod, "_probe_freerdp_version", lambda *_a, **_kw: (major, 0, 0))
    cmd, _ = rdp_mod.build_rdp_command(
        _url_cfg(), app_executable="OUTLOOK.EXE", file_path=file_path
    )
    return cmd


@pytest.mark.parametrize("major", [3, 2])
def test_url_open_is_not_file_wrapped(monkeypatch, major) -> None:
    # #833 control: a routable URL keeps flowing verbatim to the app; only real
    # file paths take the wscript + launch_file.vbs wrapper.
    cmd = _build_url(monkeypatch, "mailto:foo@bar.com", major=major)

    assert not any("launch_file.vbs" in c for c in cmd)
    assert not any("wscript.exe" in c for c in cmd)
    if major >= 3:
        app = next(c for c in cmd if c.startswith("/app:"))
        assert 'cmd:"mailto:foo@bar.com"' in app
    else:
        assert '/app-cmd:"mailto:foo@bar.com"' in cmd


def test_url_scheme_bypasses_unc_freerdp3(monkeypatch) -> None:
    # #421/#694: a mailto: URL is routed to the /app cmd verbatim, not mapped to
    # a \\tsclient\home UNC (which would raise "outside home").
    cmd = _build_url(monkeypatch, "mailto:foo@bar.com")
    app = next(c for c in cmd if c.startswith("/app:"))
    assert 'cmd:"mailto:foo@bar.com"' in app
    assert "tsclient" not in app


def test_url_scheme_freerdp2(monkeypatch) -> None:
    cmd = _build_url(monkeypatch, "slack://team/x", major=2)
    assert '/app-cmd:"slack://team/x"' in cmd


def test_url_comma_quote_sanitized(monkeypatch) -> None:
    cmd = _build_url(monkeypatch, 'slack://team,chan"x')
    app = next(c for c in cmd if c.startswith("/app:"))
    # comma + double-quote inside the URL are space-replaced (no sub-key inject)
    assert 'cmd:"slack://team chan x"' in app


def test_file_url_still_routed_through_unc(monkeypatch, tmp_path) -> None:
    # file: is denylisted -> stays a real file open: linux_to_unc strips
    # file:// and #833 routes the result through the launch_file.vbs wrapper.
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod.Path, "home", staticmethod(lambda: tmp_path))
    doc = tmp_path / "doc.txt"
    doc.touch()
    cmd = _build_url(monkeypatch, doc.as_uri())  # file:///…/doc.txt
    _name, target, unc = _decode_file_wrapper(cmd, major=3)
    assert target == "OUTLOOK.EXE"
    assert unc == "\\\\tsclient\\home\\doc.txt"


def test_dangerous_scheme_not_routed_as_url(monkeypatch, tmp_path) -> None:
    # javascript: must NOT reach the guest as a URL; url_scheme_of returns None
    # so it falls through to linux_to_unc, which rejects it (not a $HOME path).
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(rdp_mod, "_find_media_base", lambda: None)
    with pytest.raises(RuntimeError, match="Cannot open file"):
        _build_url(monkeypatch, "javascript:alert(1)")


def test_redact_cmd_for_log_masks_password():
    # The FreeRDP argv carries the Windows password as /p: (and gateway pw as
    # /gp:); the launch log must not print either in cleartext.
    from winpodx.core.rdp import _redact_cmd_for_log

    out = _redact_cmd_for_log(
        ["xfreerdp3", "/v:127.0.0.1:3390", "/u:User", "/p:s3cr3t", "/gp:gwpass", "/cert:ignore"]
    )
    assert "s3cr3t" not in out
    assert "gwpass" not in out
    assert "/p:***" in out
    assert "/gp:***" in out
    assert "/u:User" in out  # non-secret tokens are preserved
    assert "/v:127.0.0.1:3390" in out


# #660: cfg.pod.keyboard -> FreeRDP /kbd:layout propagation


@pytest.mark.usefixtures("known_freerdp_version")
class TestKeyboardLayoutPropagation:
    def test_auto_kbd_flag_default_en_us_is_none(self):
        c = Config()
        c.pod.keyboard = "en-US"
        assert _auto_kbd_flag(c) is None

    def test_auto_kbd_flag_empty_is_none(self):
        c = Config()
        c.pod.keyboard = ""
        assert _auto_kbd_flag(c) is None

    def test_auto_kbd_flag_full_culture(self):
        c = Config()
        c.pod.keyboard = "de-DE"
        assert _auto_kbd_flag(c) == "/kbd:layout:0x00000407"

    def test_auto_kbd_flag_bare_language_fallback(self):
        c = Config()
        c.pod.keyboard = "hu"
        assert _auto_kbd_flag(c) == "/kbd:layout:0x0000040e"

    def test_auto_kbd_flag_culture_prefix_fallback(self):
        # Unknown region but known language prefix -> falls back to the language.
        c = Config()
        c.pod.keyboard = "fr-BE"
        assert _auto_kbd_flag(c) == "/kbd:layout:0x0000040c"

    def test_auto_kbd_flag_unmapped_is_none(self):
        c = Config()
        c.pod.keyboard = "xx-YY"
        assert _auto_kbd_flag(c) is None

    def _cfg(self):
        c = Config()
        c.rdp.ip = "127.0.0.1"
        c.rdp.port = 3390
        c.rdp.user = "TestUser"
        c.rdp.password = "secret"
        c.rdp.extra_flags = ""
        c.pod.backend = "manual"
        return c

    def test_non_default_keyboard_appends_kbd(self, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg = self._cfg()
        cfg.pod.keyboard = "hu-HU"
        cmd, _ = build_rdp_command(cfg)
        assert "/kbd:layout:0x0000040e" in cmd

    def test_default_keyboard_does_not_append_kbd(self, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg = self._cfg()  # default en-US
        cmd, _ = build_rdp_command(cfg)
        assert not any(c.startswith("/kbd") for c in cmd)

    def test_user_extra_flags_kbd_wins(self, monkeypatch):
        monkeypatch.setattr(
            "winpodx.core.rdp.find_freerdp",
            lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
        )
        cfg = self._cfg()
        cfg.pod.keyboard = "hu-HU"  # would auto-map to 0x040e
        cfg.rdp.extra_flags = "/kbd:layout:0x00000409"  # user forces US
        cmd, _ = build_rdp_command(cfg)
        kbd_flags = [c for c in cmd if c.startswith("/kbd")]
        assert kbd_flags == ["/kbd:layout:0x00000409"]  # only the user's, no auto


# --- #785: one shared FreeRDP version probe + RAIL warning -------------------


class TestFreerdpVersionProbe:
    """The cached diagnostic probe supports native and Flatpak clients."""

    def _reset(self, monkeypatch):
        import winpodx.core.rdp as rdp_mod

        monkeypatch.setattr(rdp_mod, "_FREERDP_VERSION_CACHE", rdp_mod._UNPROBED)
        return rdp_mod

    def test_parses_version_triple(self, monkeypatch):
        rdp_mod = self._reset(monkeypatch)
        monkeypatch.setattr(
            rdp_mod, "find_freerdp", lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp")
        )

        class _Res:
            stdout = "This is FreeRDP version 3.5.1 (release)\n"
            stderr = ""

        monkeypatch.setattr(rdp_mod.subprocess, "run", lambda *a, **k: _Res())
        assert rdp_mod.freerdp_version() == (3, 5, 1)

    def test_flatpak_launcher_string_is_split(self, monkeypatch):
        # Regression: running the whole "flatpak run ..." string as one argv
        # element raised FileNotFoundError, so no version was ever detected on
        # Flatpak hosts and the RAIL warning silently never fired.
        rdp_mod = self._reset(monkeypatch)
        launcher = "flatpak run --branch=stable com.freerdp.FreeRDP"
        monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: (launcher, "flatpak"))
        seen: list[list[str]] = []

        class _Res:
            stdout = "This is FreeRDP version 3.7.0\n"
            stderr = ""

        def _run(cmd, *a, **k):
            seen.append(cmd)
            return _Res()

        monkeypatch.setattr(rdp_mod.subprocess, "run", _run)
        assert rdp_mod.freerdp_version() == (3, 7, 0)
        assert seen[0] == ["flatpak", "run", "--branch=stable", "com.freerdp.FreeRDP", "--version"]

    def test_failed_probe_is_cached(self, monkeypatch):
        rdp_mod = self._reset(monkeypatch)
        monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: None)
        calls = []
        monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: (calls.append(1), None)[1])
        assert rdp_mod.freerdp_version() is None
        assert rdp_mod.freerdp_version() is None
        assert len(calls) == 1  # not re-probed


class TestFreerdpRailWarning:
    def test_warns_below_floor(self, monkeypatch):
        import winpodx.core.rdp as rdp_mod

        monkeypatch.setattr(rdp_mod, "freerdp_version", lambda: (3, 5, 1))
        msg = rdp_mod.freerdp_rail_warning()
        assert msg is not None and "3.5.1" in msg and "3.6.0" in msg

    def test_silent_at_floor(self, monkeypatch):
        import winpodx.core.rdp as rdp_mod

        monkeypatch.setattr(rdp_mod, "freerdp_version", lambda: (3, 6, 0))
        assert rdp_mod.freerdp_rail_warning() is None

    def test_silent_when_version_unknown(self, monkeypatch):
        # An undetectable version must not produce a scary message.
        import winpodx.core.rdp as rdp_mod

        monkeypatch.setattr(rdp_mod, "freerdp_version", lambda: None)
        assert rdp_mod.freerdp_rail_warning() is None


def test_rdp_session_properties_and_stderr_tail(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    session = rdp_mod.RDPSession(app_name="excel")
    assert session.pid_file == tmp_path / "excel.cproc"
    assert session.stderr_log == tmp_path / "excel.stderr"
    assert session.stderr_tail == b""
    assert session.is_running is False

    session.stderr_log.write_bytes(b"x" * 3000)
    session.process = _FakeProc()
    assert session.stderr_tail == b"x" * 2048
    assert session.is_running is True


def test_media_redirect_base_uses_placeholder_when_no_mount(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod
    from winpodx.utils import paths

    monkeypatch.setattr(rdp_mod, "_find_media_base", lambda: None)
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    result = rdp_mod._media_redirect_base()
    assert result == tmp_path / "media"
    assert result.is_dir()


def test_freerdp_version_accepts_major_minor(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "_FREERDP_VERSION_CACHE", rdp_mod._UNPROBED)
    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("xfreerdp3", "xfreerdp"))
    result = type("Result", (), {"stdout": "FreeRDP version 3.27\n", "stderr": ""})()
    monkeypatch.setattr(rdp_mod.subprocess, "run", lambda *a, **k: result)
    assert rdp_mod.freerdp_version() == (3, 27, 0)


@pytest.mark.parametrize(
    ("session", "source", "app", "monitor_mode", "build", "uses_sdl"),
    [
        ("wayland", "auto", True, "span", "3.33.1 sdl3", True),
        ("wayland", "auto", True, "multimon", "3.33.1 sdl3", True),
        ("wayland", "auto", True, "off", "3.33.1 sdl3", False),
        ("wayland", "auto", True, "span", "3.33.0 sdl3", False),
        ("wayland", "auto", True, "span", "3.33.1 sdl2", False),
        ("wayland", "auto", True, "span", "3.33.1 incompatible", False),
        ("wayland", "native", True, "span", "3.33.1 sdl3", False),
        ("wayland", "auto", False, "span", "3.33.1 sdl3", False),
        ("x11", "auto", True, "span", "3.33.1 sdl3", False),
    ],
)
def test_wayland_remoteapp_client_and_layout(
    monkeypatch, tmp_path, session, source, app, monitor_mode, build, uses_sdl
):
    from winpodx.core import rdp

    monkeypatch.setenv("XDG_SESSION_TYPE", session)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wl")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("SDL_VIDEODRIVER", raising=False)
    monkeypatch.setattr(rdp, "_FREERDP_CACHE", {})
    monkeypatch.setattr(rdp, "_FREERDP_VERSION_CACHE", rdp._UNPROBED)
    monkeypatch.setattr(rdp, "_auto_kbd_flag", lambda cfg: None)
    monkeypatch.setattr("winpodx.display.layout.has_mixed_scale", lambda: False)
    paths = {"sdl-freerdp": "/bin/sdl-freerdp", "xfreerdp": "/bin/xfreerdp"}
    monkeypatch.setattr(rdp.shutil, "which", paths.get)

    version, frontend = build.split()

    def run(args, *, env=None, **_kwargs):
        if args[0] == paths["xfreerdp"]:
            return CompletedProcess(args, 0, "FreeRDP version 3.33.1", "")
        assert env["SDL_VIDEODRIVER"] == "wayland"
        assert env["WAYLAND_DISPLAY"] == str(tmp_path / "wl")
        if frontend == "incompatible":
            return CompletedProcess(args, 1, "", "SDL_Init failed")
        options = f"WITH_CLIENT_{frontend.upper()}=ON WITH_WAYLAND=ON"
        return CompletedProcess(args, 0, f"FreeRDP version [sdl-freerdp] {version}\n{options}", "")

    monkeypatch.setattr(rdp.subprocess, "run", run)
    cfg = Config()
    cfg.pod.backend = "manual"
    cfg.rdp.user = "tester"
    cfg.rdp.password = "fixture-password"
    cfg.rdp.freerdp_source = source
    cfg.rdp.multimon = monitor_mode
    # A user-supplied legacy /span must not sneak into the SDL command.
    extra = "/span" if uses_sdl else ""
    with socket.socket(socket.AF_UNIX) as wayland_socket:
        wayland_socket.bind(str(tmp_path / "wl"))
        cmd, _ = build_rdp_command(
            cfg,
            app_executable=r"C:\Windows\notepad.exe" if app else None,
            extra_args=extra,
        )

    assert cmd[0] == paths["sdl-freerdp" if uses_sdl else "xfreerdp"]
    assert "/sec:rdp:off" in cmd
    assert ("-sdl-connection-dialog" in cmd) == uses_sdl
    assert ("/span" in cmd) == (app and monitor_mode == "span" and not uses_sdl)
    assert ("/multimon" in cmd) == (app and monitor_mode == "multimon")
    assert ("/dynamic-resolution" in cmd) == (not app)


@pytest.mark.parametrize("managed_works", [True, False])
def test_wayland_prefers_managed_client(monkeypatch, tmp_path, managed_works):
    from winpodx.core import rdp

    prefix = tmp_path / "private venv"
    binary = prefix / "share/winpodx/freerdp/bin/sdl3-freerdp"
    binary.parent.mkdir(parents=True)
    binary.touch()
    monkeypatch.setattr(rdp.sys, "prefix", str(prefix))
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", str(tmp_path / "wl"))
    monkeypatch.delenv("SDL_VIDEODRIVER", raising=False)
    monkeypatch.setattr(rdp.shutil, "which", lambda name: "/usr/bin/sdl-freerdp")
    monkeypatch.setattr(
        rdp, "_sdl_wayland_has_rail", lambda path, _: managed_works or path != str(binary)
    )
    cfg = Config()
    cfg.pod.backend = "manual"
    cfg.rdp.user = "tester"
    cfg.rdp.password = "fixture-password"
    cfg.rdp.multimon = "span"
    with socket.socket(socket.AF_UNIX) as wayland_socket:
        wayland_socket.bind(str(tmp_path / "wl"))
        found = rdp._select_launch_client(cfg, True, None)
        assert found == (str(binary) if managed_works else "/usr/bin/sdl-freerdp", "sdl-wayland")
        cmd, _ = rdp.build_rdp_command(
            cfg, app_executable=r"C:\Windows\explorer.exe", _client=found
        )
        assert cmd[0] == found[0]


def test_wayland_rail_app_ids_match_only_installed_unambiguous_launchers(monkeypatch, tmp_path):
    from base64 import b64decode

    from winpodx.core.app import AppInfo
    from winpodx.core.rdp import _wayland_rail_app_ids

    icon = tmp_path / "Calculator icon.png"
    icon.write_bytes(
        b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
            "AAAAC0lEQVR42mP8/x8AAwMCAO+jVioAAAAASUVORK5CYII="
        )
    )
    linked = tmp_path / "linked.png"
    linked.symlink_to(icon)
    apps = [
        AppInfo(
            "calculator",
            "Calculator",
            "unused",
            icon_path=str(icon),
            launch_uri="Microsoft.Calculator_test!App",
        ),
        AppInfo("tool-a", "Tool A", r"C:\VendorA\Tool.exe", icon_path=str(linked)),
        AppInfo("tool-b", "Tool B", r"C:\VendorB\Tool.exe"),
        AppInfo("private", "Private", r"C:\private.exe", hidden=True),
        AppInfo("uninstalled", "Uninstalled", r"C:\uninstalled.exe"),
    ]
    monkeypatch.setattr("winpodx.core.app.list_available_apps", lambda: apps)
    monkeypatch.setattr("winpodx.utils.paths.applications_dir", lambda: tmp_path)
    for app in apps[:-1]:
        (tmp_path / f"winpodx-{app.name}.desktop").touch()

    assert {tuple(row.split("\t")) for row in _wayland_rail_app_ids().splitlines()} == {
        ("microsoft.calculator_test!app", "winpodx-calculator", str(icon)),
        (r"c:\vendora\tool.exe", "winpodx-tool-a"),
        (r"c:\vendorb\tool.exe", "winpodx-tool-b"),
    }


def test_find_freerdp_auto_prefers_current_native(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    native = ("/usr/bin/xfreerdp3", "xfreerdp")
    flatpak = (rdp_mod._FLATPAK_FREERDP_CMD, "flatpak")
    monkeypatch.setattr(rdp_mod, "_FREERDP_CACHE", {})
    monkeypatch.setattr(rdp_mod, "_find_native_freerdp", lambda: native)
    monkeypatch.setattr(rdp_mod, "_find_flatpak_freerdp", lambda: flatpak)
    calls: list[list[str]] = []
    result = type("Result", (), {"stdout": "FreeRDP version 3.27.0\n", "stderr": ""})()

    def run(cmd, **_kwargs):
        calls.append(cmd)
        return result

    monkeypatch.setattr(rdp_mod.subprocess, "run", run)

    assert rdp_mod.find_freerdp() == native
    assert calls == [["/usr/bin/xfreerdp3", "--version"]]


def test_find_freerdp_auto_uses_flatpak_for_old_native(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    native = ("/usr/bin/xfreerdp3", "xfreerdp")
    flatpak = (rdp_mod._FLATPAK_FREERDP_CMD, "flatpak")
    monkeypatch.setattr(rdp_mod, "_FREERDP_CACHE", {})
    monkeypatch.setattr(rdp_mod, "_find_native_freerdp", lambda: native)
    monkeypatch.setattr(rdp_mod, "_find_flatpak_freerdp", lambda: flatpak)
    calls: list[list[str]] = []
    result = type("Result", (), {"stdout": "FreeRDP version 3.5.1\n", "stderr": ""})()

    def run(cmd, **_kwargs):
        calls.append(cmd)
        return result

    monkeypatch.setattr(rdp_mod.subprocess, "run", run)

    assert rdp_mod.find_freerdp() == flatpak
    assert calls == [["/usr/bin/xfreerdp3", "--version"]]


def test_find_freerdp_auto_keeps_old_native_without_flatpak(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    native = ("/usr/bin/xfreerdp3", "xfreerdp")
    monkeypatch.setattr(rdp_mod, "_FREERDP_CACHE", {})
    monkeypatch.setattr(rdp_mod, "_find_native_freerdp", lambda: native)
    monkeypatch.setattr(rdp_mod, "_find_flatpak_freerdp", lambda: None)
    calls: list[list[str]] = []
    result = type("Result", (), {"stdout": "FreeRDP version 3.5.1\n", "stderr": ""})()

    def run(cmd, **_kwargs):
        calls.append(cmd)
        return result

    monkeypatch.setattr(rdp_mod.subprocess, "run", run)

    assert rdp_mod.find_freerdp() == native
    assert calls == [["/usr/bin/xfreerdp3", "--version"]]


def test_find_native_freerdp_checks_rail_then_sdl(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(
        rdp_mod.shutil,
        "which",
        lambda name: "/usr/bin/sdl-freerdp3" if name == "sdl-freerdp3" else None,
    )
    assert rdp_mod._find_native_freerdp() == ("/usr/bin/sdl-freerdp3", "sdl")


def test_find_flatpak_freerdp_success_and_missing_binary(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    installed = type(
        "Result", (), {"returncode": 0, "stdout": "org.example.App\ncom.freerdp.FreeRDP\n"}
    )()
    monkeypatch.setattr(rdp_mod.subprocess, "run", lambda *a, **k: installed)
    assert rdp_mod._find_flatpak_freerdp() == (rdp_mod._FLATPAK_FREERDP_CMD, "flatpak")

    def missing(*_args, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(rdp_mod.subprocess, "run", missing)
    assert rdp_mod._find_flatpak_freerdp() is None


def test_resolve_password_askpass_success_and_fallback(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    cfg = Config()
    cfg.rdp.password = "configured"
    cfg.rdp.askpass = "secret-tool lookup winpodx rdp"
    monkeypatch.setattr(rdp_mod.shutil, "which", lambda _name: "/usr/bin/secret-tool")
    success = type("Result", (), {"returncode": 0, "stdout": "from-helper\n"})()
    monkeypatch.setattr(rdp_mod.subprocess, "run", lambda *a, **k: success)
    assert rdp_mod._resolve_password(cfg) == "from-helper"

    monkeypatch.setattr(rdp_mod.shutil, "which", lambda _name: None)
    assert rdp_mod._resolve_password(cfg) == "configured"


def test_build_rdp_command_rejects_invalid_uwp_aumid(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "find_freerdp", lambda *a, **k: ("xfreerdp3", "xfreerdp"))
    cfg = _url_cfg()
    with pytest.raises(RuntimeError, match="Invalid UWP AUMID"):
        rdp_mod.build_rdp_command(cfg, launch_uri="Calculator,cmd:evil")


def test_find_existing_session_reuses_valid_freerdp_pid(monkeypatch, tmp_path):
    from winpodx.core import process as process_mod
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(process_mod, "is_freerdp_pid", lambda pid: pid == 4321)
    (tmp_path / "word.cproc").write_text("4321")
    session = rdp_mod._find_existing_session("word")
    assert session is not None
    assert session.app_name == "word"
    assert (tmp_path / "word.cproc").exists()


def test_find_existing_session_removes_corrupt_pid_file(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    pid_file = tmp_path / "word.cproc"
    pid_file.write_text("not-a-pid")
    assert rdp_mod._find_existing_session("word") is None
    assert not pid_file.exists()


def test_reaper_waits_and_removes_pid_file(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    waited: list[bool] = []

    class _ExitedProc:
        def wait(self):
            waited.append(True)

    session = rdp_mod.RDPSession(app_name="word", process=_ExitedProc())
    session.pid_file.write_text("123")
    rdp_mod._reaper_thread(session)
    assert waited == [True]
    assert not session.pid_file.exists()


def test_early_exit_stderr_reports_exit_without_sleep(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)

    class _ExitedProc:
        def poll(self):
            return 12

    session = rdp_mod.RDPSession(app_name="word", process=_ExitedProc())
    session.stderr_log.write_text("connection rejected")
    assert rdp_mod._early_exit_stderr(session, settle=0) == "connection rejected"


def test_read_stderr_log_returns_explicit_error(tmp_path):
    from winpodx.core.rdp import _read_stderr_log

    result = _read_stderr_log(tmp_path / "missing.stderr")
    assert result.startswith("(could not read stderr log")


def test_drain_window_setup_log_timeout_is_nonfatal():
    import subprocess

    from winpodx.core import rdp as rdp_mod

    class _Helper:
        returncode = None

        def communicate(self, timeout):
            assert timeout == 120
            raise subprocess.TimeoutExpired("window-setup", timeout)

    assert rdp_mod._drain_window_setup_log(_Helper()) is None


def test_spawn_detached_writes_cproc_pid(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)

    class _Spawned:
        pid = 7654

    monkeypatch.setattr(rdp_mod.subprocess, "Popen", lambda *a, **k: _Spawned())
    session = rdp_mod._spawn_detached(rdp_mod.RDPSession("excel"), ["xfreerdp3"])
    assert session.process is not None
    assert session.pid_file.read_text() == "7654"
    assert (session.pid_file.stat().st_mode & 0o777) == 0o600


def test_spawn_detached_failure_removes_cproc(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)

    def fail(*_args, **_kwargs):
        raise OSError("spawn failed")

    monkeypatch.setattr(rdp_mod.subprocess, "Popen", fail)
    session = rdp_mod.RDPSession("excel")
    with pytest.raises(OSError, match="spawn failed"):
        rdp_mod._spawn_detached(session, ["xfreerdp3"])
    assert not session.pid_file.exists()


def test_wait_session_interactive_ready_without_sleep(monkeypatch):
    from winpodx.core import agent as agent_mod
    from winpodx.core import rdp as rdp_mod

    class _Response:
        stdout = "READY\n"

    class _Agent:
        def __init__(self, _cfg):
            pass

        def health(self):
            return None

        def exec(self, command, timeout):
            assert "SessionId" in command
            assert timeout == 10
            return _Response()

    monkeypatch.setattr(agent_mod, "AgentClient", _Agent)
    assert rdp_mod._wait_session_interactive(Config(), timeout=1) is True


def test_relist_uwp_taskbar_stops_on_scan_error(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod.shutil, "which", lambda _name: "/usr/bin/wmctrl")

    def fail(*_args, **_kwargs):
        raise OSError("display closed")

    monkeypatch.setattr(rdp_mod.subprocess, "run", fail)
    assert rdp_mod._relist_uwp_taskbar("calc") is None


def test_apply_window_icon_sets_each_matching_window_once(monkeypatch, tmp_path):
    import time

    from winpodx.core import rdp as rdp_mod

    icon = tmp_path / "excel.png"
    icon.touch()
    output = "0x10 0 RAIL.excel host One\n0x10 0 RAIL.excel host One duplicate\n"
    result = type("Result", (), {"stdout": output})()
    applied: list[int] = []
    monkeypatch.setattr(rdp_mod.shutil, "which", lambda _name: "/usr/bin/wmctrl")
    monkeypatch.setattr(rdp_mod, "_window_icon_cardinals", lambda _path: [1, 1, 0xFF00FF00])
    monkeypatch.setattr(rdp_mod.subprocess, "run", lambda *a, **k: result)
    monkeypatch.setattr(
        rdp_mod, "_set_net_wm_icon", lambda win_id, _data: applied.append(win_id) or True
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    rdp_mod._apply_window_icon("excel", str(icon))
    assert applied == [0x10]


def test_count_rail_windows_nonzero_exit_is_scan_failure(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    result = type("Result", (), {"returncode": 1, "stdout": ""})()
    monkeypatch.setattr(rdp_mod.subprocess, "run", lambda *a, **k: result)
    assert rdp_mod._count_rail_windows("wmctrl", "RAIL.excel") is None


def test_window_reaper_noop_without_process():
    from winpodx.core import rdp as rdp_mod

    assert rdp_mod._window_reaper(rdp_mod.RDPSession("excel"), "excel") is None


def test_launch_desktop_delegates_exact_arguments(monkeypatch):
    from winpodx.core import rdp as rdp_mod

    expected = rdp_mod.RDPSession("desktop")
    captured: dict = {}

    def fake_launch(cfg, **kwargs):
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(rdp_mod, "launch_app", fake_launch)
    assert rdp_mod.launch_desktop(Config(), extra_args="/gdi:sw") is expected
    assert captured == {"app_executable": None, "file_path": None, "extra_args": "/gdi:sw"}


def test_linux_to_unc_relative_path_and_invalid_windows_character(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(rdp_mod.Path, "cwd", staticmethod(lambda: tmp_path))
    assert rdp_mod.linux_to_unc("Docs/report.txt") == "\\\\tsclient\\home\\Docs\\report.txt"
    with pytest.raises(ValueError, match="invalid for Windows"):
        rdp_mod.linux_to_unc("Docs/bad?.txt")


def test_validate_flag_strict_device_redirects_reject_paths():
    from winpodx.core.rdp import _validate_flag

    assert _validate_flag("/drive:home") is True
    assert _validate_flag("/usb:auto") is True
    assert _validate_flag("/drive:home,/etc") is False
    assert _validate_flag("/serial:COM1") is False


def test_reaper_tolerates_wait_error_and_still_unlinks(monkeypatch, tmp_path):
    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)

    class _BadWait:
        def wait(self):
            raise OSError("already reaped")

    session = rdp_mod.RDPSession("excel", process=_BadWait())
    session.pid_file.write_text("123")
    rdp_mod._reaper_thread(session)
    assert not session.pid_file.exists()


def test_spawn_detached_lock_contention_returns_existing(monkeypatch, tmp_path):
    import fcntl

    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)
    existing = rdp_mod.RDPSession("excel")

    def busy(*_args):
        raise BlockingIOError

    monkeypatch.setattr(fcntl, "flock", busy)
    monkeypatch.setattr(rdp_mod, "_find_existing_session", lambda _name: existing)
    assert rdp_mod._spawn_detached(rdp_mod.RDPSession("excel"), ["xfreerdp3"]) is existing


def test_spawn_detached_lock_contention_without_session_raises(monkeypatch, tmp_path):
    import fcntl

    from winpodx.core import rdp as rdp_mod

    monkeypatch.setattr(rdp_mod, "runtime_dir", lambda: tmp_path)

    def busy(*_args):
        raise BlockingIOError

    monkeypatch.setattr(fcntl, "flock", busy)
    monkeypatch.setattr(rdp_mod, "_find_existing_session", lambda _name: None)
    with pytest.raises(RuntimeError, match="Could not acquire lock for excel"):
        rdp_mod._spawn_detached(rdp_mod.RDPSession("excel"), ["xfreerdp3"])


def test_wait_session_interactive_health_failure_is_nonblocking(monkeypatch):
    from winpodx.core import agent as agent_mod
    from winpodx.core import rdp as rdp_mod

    class _Agent:
        def __init__(self, _cfg):
            pass

        def health(self):
            raise OSError("agent down")

    monkeypatch.setattr(agent_mod, "AgentClient", _Agent)
    assert rdp_mod._wait_session_interactive(Config(), timeout=1) is False


def test_wait_session_interactive_agent_error_is_nonblocking(monkeypatch):
    from winpodx.core import agent as agent_mod
    from winpodx.core import rdp as rdp_mod

    class _Agent:
        def __init__(self, _cfg):
            pass

        def health(self):
            return None

        def exec(self, _command, timeout):
            raise agent_mod.AgentError("probe failed")

    monkeypatch.setattr(agent_mod, "AgentClient", _Agent)
    assert rdp_mod._wait_session_interactive(Config(), timeout=1) is False


def test_wait_session_interactive_timeout_without_real_sleep(monkeypatch):
    import time

    from winpodx.core import agent as agent_mod
    from winpodx.core import rdp as rdp_mod

    class _Response:
        stdout = "LOCKED"

    class _Agent:
        def __init__(self, _cfg):
            pass

        def health(self):
            return None

        def exec(self, _command, timeout):
            return _Response()

    ticks = iter([0.0, 0.0, 2.0])
    monkeypatch.setattr(agent_mod, "AgentClient", _Agent)
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    assert rdp_mod._wait_session_interactive(Config(), timeout=1) is False


def test_launch_app_window_setup_spawn_failure_is_nonfatal(monkeypatch, tmp_path):
    rdp_mod, _spawned = _patch_launch_to_spawn(
        monkeypatch, tmp_path, ["xfreerdp3", "/v:127.0.0.1", "notepad"]
    )
    monkeypatch.setattr(rdp_mod, "_early_exit_stderr", lambda _session: None)

    class _Thread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            return None

    monkeypatch.setattr(rdp_mod.threading, "Thread", _Thread)
    monkeypatch.setattr(
        rdp_mod.subprocess,
        "Popen",
        lambda *a, **k: (_ for _ in ()).throw(OSError("helper unavailable")),
    )
    cfg = Config()
    cfg.pod.backend = "manual"
    session = rdp_mod.launch_app(cfg, app_executable="notepad.exe")
    assert session.process is not None
