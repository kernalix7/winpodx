# SPDX-License-Identifier: MIT
"""Tests added by the 5th-round core-team audit."""

from __future__ import annotations

import logging
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from winpodx.core.config import Config, PodConfig
from winpodx.core.pod import PodState, check_rdp_port, pod_status

# H3


def test_check_rdp_port_still_accepts_port_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = MagicMock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr("winpodx.core.pod.health.socket.create_connection", connect)
    assert check_rdp_port("127.0.0.1", 1, timeout=0.1) is False
    connect.assert_called_once_with(("127.0.0.1", 1), timeout=0.1)


# H4


def test_podstate_has_paused():
    assert PodState.PAUSED.value == "paused"


def test_pod_status_reports_paused(monkeypatch):
    cfg = Config()

    fake_backend = MagicMock()
    fake_backend.is_running.return_value = True
    fake_backend.is_paused.return_value = True

    with patch("winpodx.core.pod.backend.get_backend", return_value=fake_backend):
        s = pod_status(cfg)

    assert s.state == PodState.PAUSED
    assert s.state.value == "paused"


def test_pod_status_falls_through_when_not_paused(monkeypatch):
    cfg = Config()

    fake_backend = MagicMock()
    fake_backend.is_running.return_value = True
    fake_backend.is_paused.return_value = False

    with (
        patch("winpodx.core.pod.backend.get_backend", return_value=fake_backend),
        patch("winpodx.core.pod.backend.check_rdp_port", return_value=True),
    ):
        s = pod_status(cfg)

    assert s.state == PodState.RUNNING


def test_podman_backend_is_paused_checks_state():
    from winpodx.backend.podman import PodmanBackend

    cfg = Config()
    backend = PodmanBackend(cfg)

    fake_result = MagicMock()
    fake_result.returncode = 0
    fake_result.stdout = "paused\n"
    fake_result.stderr = ""

    with patch("winpodx.backend.podman.subprocess.run", return_value=fake_result):
        assert backend.is_paused() is True
        assert backend.is_running() is True


def test_docker_backend_is_paused_checks_state():
    from winpodx.backend.docker import DockerBackend

    cfg = Config()
    backend = DockerBackend(cfg)

    fake_result = MagicMock()
    fake_result.returncode = 0
    fake_result.stdout = "paused\n"
    fake_result.stderr = ""

    with patch("winpodx.backend.docker.subprocess.run", return_value=fake_result):
        assert backend.is_paused() is True
        assert backend.is_running() is True


def test_manual_backend_never_paused():
    from winpodx.backend.manual import ManualBackend

    cfg = Config()
    assert ManualBackend(cfg).is_paused() is False


# H5


def test_password_filter_clears_args():
    # record.args must be reset to () after sanitization.
    from winpodx.utils.logging import PasswordFilter

    pw_filter = PasswordFilter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="token=%s user=%s",
        args=("sekret123", "alice"),
        exc_info=None,
    )

    pw_filter.filter(record)

    assert record.args == ()
    assert "sekret123" not in record.getMessage()
    assert "token=***" in record.getMessage()

    assert record.getMessage() == record.getMessage()


def test_password_filter_redacts_freerdp_password_switch():
    from winpodx.utils.logging import PasswordFilter

    pw_filter = PasswordFilter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="xfreerdp /u:User /p:sekret123 /v:127.0.0.1:3390",
        args=(),
        exc_info=None,
    )

    pw_filter.filter(record)

    assert "/p:sekret123" not in record.getMessage()
    assert "/p:***" in record.getMessage()


def test_password_filter_passes_through_clean_records():
    from winpodx.utils.logging import PasswordFilter

    pw_filter = PasswordFilter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="plain message %s",
        args=("arg",),
        exc_info=None,
    )
    assert pw_filter.filter(record) is True
    assert record.getMessage() == "plain message arg"


def test_password_filter_redacts_traceback_argv(monkeypatch, tmp_path):
    from winpodx.utils.logging import setup_logging

    monkeypatch.setattr("winpodx.utils.paths.config_dir", lambda: tmp_path)
    logger = logging.getLogger("winpodx")
    monkeypatch.setattr(logger, "handlers", [])
    backup = tmp_path / "winpodx.log.1"
    backup.touch()
    backup.chmod(0o644)
    target = tmp_path / "unrelated.log"
    target.touch()
    target.chmod(0o644)
    (tmp_path / "winpodx.log.2").symlink_to(target)
    monkeypatch.setattr(logger, "level", logger.level)
    setup_logging()
    path = tmp_path / "winpodx.log"
    handler = next(h for h in logger.handlers if isinstance(h, logging.FileHandler))
    try:
        assert backup.stat().st_mode & 0o777 == 0o600
        assert target.stat().st_mode & 0o777 == 0o644
        # Exercise the same handler before and after rollover.
        for _ in range(2):
            secret = """secret 'with' "quotes" and spaces"""
            try:
                raise subprocess.TimeoutExpired(["xfreerdp", f"/p:{secret}", "/v:localhost"], 1)
            except subprocess.TimeoutExpired:
                logger.exception("FreeRDP command failed")
            output = path.read_text()
            assert " and spaces" not in output
            assert "TimeoutExpired" in output
            assert "/p:***" in output
            assert "/v:localhost" in output
            assert path.stat().st_mode & 0o777 == 0o600
            handler.doRollover()
            assert (tmp_path / "winpodx.log.1").stat().st_mode & 0o777 == 0o600
    finally:
        for log_handler in logger.handlers:
            log_handler.close()


def test_inaccessible_log_backup_does_not_disable_file_logging(monkeypatch, tmp_path):
    import errno
    import os

    from winpodx.utils.logging import setup_logging

    backups = [tmp_path / f"winpodx.log.{index}" for index in (1, 2)]
    for backup in backups:
        backup.touch()
        backup.chmod(0o644)
    inaccessible_inode = backups[0].stat().st_ino
    chmod = os.fchmod

    def fchmod(fd, mode):
        if os.fstat(fd).st_ino == inaccessible_inode:
            raise PermissionError(errno.EPERM, "foreign-owned backup")
        chmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", fchmod)
    monkeypatch.setattr("winpodx.utils.paths.config_dir", lambda: tmp_path)
    logger = logging.getLogger("winpodx")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "level", logger.level)
    setup_logging(level=logging.INFO)
    try:
        logger.info("File logging still works")
        output = (tmp_path / "winpodx.log").read_text()
        assert "Could not secure log backup" in output and "winpodx.log.1" in output
        assert "File logging still works" in output
        assert backups[1].stat().st_mode & 0o777 == 0o600
    finally:
        for handler in logger.handlers:
            handler.close()


# H6


@pytest.mark.parametrize("backend_name", ["podman", "docker"])
def test_sec_tls_applied_for_managed_backends(backend_name, monkeypatch):
    from winpodx.core.rdp import build_rdp_command

    monkeypatch.setattr(
        "winpodx.core.rdp.find_freerdp",
        lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
    )
    cfg = Config()
    cfg.rdp.user = "User"
    cfg.rdp.password = "p"
    cfg.pod.backend = backend_name

    cmd, _ = build_rdp_command(cfg)
    assert "/sec:tls" in cmd, f"/sec:tls missing for backend {backend_name!r}"


@pytest.mark.parametrize(
    ("version", "expected"),
    [((2, 11, 7), "-sec-rdp"), ((3, 33, 1), "/sec:rdp:off"), (None, None)],
)
def test_manual_backend_disables_only_legacy_rdp_security(monkeypatch, version, expected):
    """Let FreeRDP negotiate TLS or NLA, retaining TOFU for remote hosts."""
    from winpodx.core.rdp import build_rdp_command

    monkeypatch.setattr(
        "winpodx.core.rdp.find_freerdp",
        lambda *a, **k: ("/usr/bin/xfreerdp3", "xfreerdp"),
    )
    probe = MagicMock(return_value=version)
    monkeypatch.setattr("winpodx.core.rdp._probe_freerdp_version", probe)
    cfg = Config()
    cfg.rdp.user = "User"
    cfg.rdp.password = "p"
    cfg.rdp.ip = "192.168.1.50"
    cfg.rdp.port = 3389
    cfg.pod.backend = "manual"

    if expected is None:
        with pytest.raises(RuntimeError, match="Cannot determine the FreeRDP version"):
            build_rdp_command(cfg)
        return

    cmd, _ = build_rdp_command(cfg)
    probe.assert_called_once_with(("/usr/bin/xfreerdp3", "xfreerdp"), env=None)
    assert [arg for arg in cmd if arg.startswith(("/sec:", "-sec-"))] == [expected]
    assert "/cert:tofu" in cmd
    assert "/v:192.168.1.50:3389" in cmd


# H10


def test_terminate_tracked_sessions_signals_known_pids(tmp_path, monkeypatch):
    # The helper must SIGTERM only PIDs that is_freerdp_pid accepts.
    import os
    import subprocess

    from winpodx.core import process as proc_mod
    from winpodx.core import provisioner
    from winpodx.core.process import TrackedProcess

    child = subprocess.Popen(["sleep", "30"])  # noqa: S603,S607
    try:
        fake_sessions = [TrackedProcess(app_name="x", pid=child.pid)]

        call_count = {"n": 0}

        def fake_is_freerdp(pid):
            call_count["n"] += 1
            if call_count["n"] <= 2:
                return True
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

        monkeypatch.setattr(proc_mod, "list_active_sessions", lambda: fake_sessions)
        monkeypatch.setattr(proc_mod, "is_freerdp_pid", fake_is_freerdp)

        signalled = provisioner.terminate_tracked_sessions(timeout=2.0)
        assert signalled == 1

        child.wait(timeout=5)
        assert child.returncode is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_terminate_tracked_sessions_skips_non_freerdp(tmp_path, monkeypatch):
    from winpodx.core import process as proc_mod
    from winpodx.core import provisioner
    from winpodx.core.process import TrackedProcess

    fake_sessions = [TrackedProcess(app_name="x", pid=1)]
    monkeypatch.setattr(proc_mod, "list_active_sessions", lambda: fake_sessions)
    monkeypatch.setattr(proc_mod, "is_freerdp_pid", lambda _pid: False)

    signalled = provisioner.terminate_tracked_sessions(timeout=0.1)
    assert signalled == 0


# M1


def test_list_available_apps_rejects_symlink_escape(tmp_path, monkeypatch):
    # A symlink in user_apps_dir pointing outside must be skipped.
    from winpodx.core import app as app_mod

    user_apps = tmp_path / "user_apps"
    user_apps.mkdir()

    legit = user_apps / "notepad"
    legit.mkdir()
    (legit / "app.toml").write_text('name = "notepad"\nexecutable = "notepad.exe"\n')

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "app.toml").write_text('name = "evil"\nexecutable = "evil.exe"\n')
    (user_apps / "evil").symlink_to(outside, target_is_directory=True)

    # v0.1.9 dropped bundled_apps_dir from list_available_apps; only
    # discovered + user dirs are sourced. Stub discovered_apps_dir to a
    # non-existent path so the symlink-escape test isolates user-dir behavior.
    empty = tmp_path / "discovered"
    empty.mkdir()
    monkeypatch.setattr(app_mod, "discovered_apps_dir", lambda: empty)
    monkeypatch.setattr(app_mod, "user_apps_dir", lambda: user_apps)

    names = [a.name for a in app_mod.list_available_apps()]
    assert "notepad" in names
    assert "evil" not in names


# M5


def test_check_freerdp_accepts_sdl(monkeypatch):
    from winpodx.utils import deps

    monkeypatch.setattr(
        "winpodx.core.rdp.find_freerdp",
        lambda *a, **k: ("/usr/bin/sdl-freerdp3", "sdl"),
    )
    result = deps.check_freerdp()
    assert result.found is True
    assert result.path == "/usr/bin/sdl-freerdp3"
    assert result.name == "sdl"


def test_check_freerdp_reports_missing(monkeypatch):
    from winpodx.utils import deps

    monkeypatch.setattr("winpodx.core.rdp.find_freerdp", lambda *a, **k: None)
    result = deps.check_freerdp()
    assert result.found is False
    assert "FreeRDP 3+" in result.note


# M8 / M9


def test_pod_config_image_and_disk_size_defaults(monkeypatch):
    """Default image is arch-aware: x86_64 hosts get DOCKUR_IMAGE_PIN."""
    import winpodx.core.config as _config
    from winpodx.core.config import DOCKUR_IMAGE_PIN

    monkeypatch.setattr(_config.platform, "machine", lambda: "x86_64")
    pod = PodConfig()
    assert pod.image == DOCKUR_IMAGE_PIN
    assert pod.disk_size == "64G"


def test_pod_config_image_defaults_arm_on_aarch64(monkeypatch):
    """On aarch64 hosts the default image switches to dockur/windows-arm.

    Regression guard for issue #141 Phase 1.
    """
    import winpodx.core.config as _config
    from winpodx.core.config import DOCKUR_IMAGE_ARM_PIN

    monkeypatch.setattr(_config.platform, "machine", lambda: "aarch64")
    pod = PodConfig()
    assert pod.image == DOCKUR_IMAGE_ARM_PIN


def test_pod_config_image_and_disk_size_fallback_on_empty(monkeypatch):
    import winpodx.core.config as _config
    from winpodx.core.config import DOCKUR_IMAGE_PIN

    monkeypatch.setattr(_config.platform, "machine", lambda: "x86_64")
    pod = PodConfig(image="", disk_size="   ")
    assert pod.image == DOCKUR_IMAGE_PIN
    assert pod.disk_size == "64G"


def test_pod_config_image_fallback_on_empty_arm(monkeypatch):
    """Empty-string image fallback honours host arch on aarch64 too."""
    import winpodx.core.config as _config
    from winpodx.core.config import DOCKUR_IMAGE_ARM_PIN

    monkeypatch.setattr(_config.platform, "machine", lambda: "aarch64")
    pod = PodConfig(image="", disk_size="   ")
    assert pod.image == DOCKUR_IMAGE_ARM_PIN


def test_pod_config_image_and_disk_size_persist(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    cfg = Config()
    cfg.pod.image = "registry.example/win:stable"
    cfg.pod.disk_size = "128G"
    cfg.save()

    loaded = Config.load()
    assert loaded.pod.image == "registry.example/win:stable"
    assert loaded.pod.disk_size == "128G"


# L4


def test_docker_wait_for_ready_uses_short_sleep(monkeypatch):
    # wait_for_ready must poll frequently (<=1s) not every 5s.
    import winpodx.backend.docker as dm

    cfg = Config()
    backend = dm.DockerBackend(cfg)

    sleeps: list[float] = []

    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        return clock["t"]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["t"] += max(seconds, 0.001)

    monkeypatch.setattr(dm.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(dm.time, "sleep", fake_sleep)
    monkeypatch.setattr(backend, "is_running", lambda: False)
    monkeypatch.setattr(backend, "is_paused", lambda: False)

    ok = backend.wait_for_ready(timeout=3)
    assert ok is False
    assert sleeps, "wait_for_ready must invoke sleep at least once"
    assert max(sleeps) <= 1.0
    assert len(sleeps) >= 2


# L5


def test_parse_scale_integer_percent():
    from winpodx.utils.compat import _parse_scale

    assert _parse_scale("140") == 140


def test_parse_scale_float_multiplier():
    from winpodx.utils.compat import _parse_scale

    assert _parse_scale("1.5") == 150


def test_parse_scale_clamps_high(caplog):
    from winpodx.utils.compat import _parse_scale

    with caplog.at_level(logging.WARNING, logger="winpodx.utils.compat"):
        assert _parse_scale("800") == 400
    assert any("clamping" in r.message for r in caplog.records)


def test_parse_scale_clamps_low(caplog):
    from winpodx.utils.compat import _parse_scale

    with caplog.at_level(logging.WARNING, logger="winpodx.utils.compat"):
        assert _parse_scale("50") == 100
    assert any("clamping" in r.message for r in caplog.records)


def test_parse_scale_non_numeric_falls_back(caplog):
    from winpodx.utils.compat import _parse_scale

    with caplog.at_level(logging.WARNING, logger="winpodx.utils.compat"):
        assert _parse_scale("abc") == 100
    assert any("not numeric" in r.message for r in caplog.records)
