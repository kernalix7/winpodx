# SPDX-License-Identifier: MIT
"""Tests for ``winpodx doctor`` (#255 PR 6)."""

from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from winpodx.cli import doctor
from winpodx.cli.doctor import (
    Finding,
    _check_autostart_entry,
    _check_config_state,
    _check_freerdp,
    _check_initialized_flag,
    _check_kvm,
    _check_pending_setup,
    handle_doctor,
)
from winpodx.core.config import Config
from winpodx.core.guest_sync import GuestVersion
from winpodx.utils.deps import DepCheck


def _stub_new_checks(monkeypatch):
    """Neutralise the 0.6.0 remediable checks so the legacy report tests
    stay deterministic regardless of host state (apps, run dir, pod)."""
    monkeypatch.setattr(doctor, "_check_stale_locks", lambda: Finding("ok", "locks"))
    monkeypatch.setattr(doctor, "_check_missing_desktop_entries", lambda: Finding("ok", "entries"))
    monkeypatch.setattr(doctor, "_check_agent_health", lambda: None)
    monkeypatch.setattr(doctor, "_check_oem_drift", lambda: None)
    monkeypatch.setattr(doctor, "_check_preflight", lambda: [])


def test_doctor_preflight_reports_failures_and_warnings_without_remediation(monkeypatch, tmp_path):
    from winpodx.setup_wizard.host_state import PreflightIssue, PreflightReport

    monkeypatch.setattr(
        "winpodx.core.config.Config.path",
        classmethod(lambda cls: tmp_path / "missing.toml"),
    )
    monkeypatch.setattr(
        "winpodx.setup_wizard.host_state.inspect_preflight",
        lambda cfg: PreflightReport(
            (
                PreflightIssue("cpu_virtualization", "Enable virtualization in firmware", False),
                PreflightIssue("subuid_configured", "Configure /etc/subuid", True),
            ),
            warnings=(PreflightIssue("ram", "Little RAM left for Linux", False),),
        ),
    )

    findings = doctor._check_preflight()

    assert [finding.severity for finding in findings] == ["fail", "fail", "warn"]
    assert all(finding.fix_id is None for finding in findings)
    assert "firmware" in findings[0].suggestion
    assert findings[2].detail == "Little RAM left for Linux"


class TestFindingFormatting:
    def test_severity_tags(self):
        assert Finding("ok", "x").severity_tag().strip() == "[OK]"
        assert Finding("warn", "x").severity_tag().strip() == "[WARN]"
        assert Finding("fail", "x").severity_tag().strip() == "[FAIL]"


class TestPendingCheck:
    def test_no_pending_returns_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        f = _check_pending_setup()
        assert f.severity == "ok"

    def test_pending_marker_returns_warn(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        cd = tmp_path / "winpodx"
        cd.mkdir(parents=True)
        (cd / ".pending_setup").write_text("wait_ready\ndiscovery\n")
        f = _check_pending_setup()
        assert f.severity == "warn"
        assert "2 item" in f.title


class TestAutostartCheck:
    def test_no_autostart_returns_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        f = _check_autostart_entry()
        assert f.severity == "ok"

    def test_autostart_missing_binary_fails(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        autostart = tmp_path / "autostart" / "winpodx-tray.desktop"
        autostart.parent.mkdir(parents=True)
        autostart.write_text("[Desktop Entry]\nExec=winpodx tray\n")
        monkeypatch.setattr("shutil.which", lambda _name: None)
        f = _check_autostart_entry()
        assert f.severity == "fail"


class TestInitializedCheck:
    def test_initialized_true_returns_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        cfg = Config()
        cfg.pod.initialized = True
        cfg.save()
        f = _check_initialized_flag()
        assert f.severity == "ok"

    def test_initialized_false_returns_warn(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        Config().save()  # initialized = False
        f = _check_initialized_flag()
        assert f.severity == "warn"


class TestConfigStateCheck:
    def test_neither_present_warns(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        monkeypatch.setattr("shutil.which", lambda _name: None)
        f = _check_config_state()
        assert f.severity == "warn"
        assert "not installed" in f.title

    def test_config_only_fails(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        Config().save()
        monkeypatch.setattr("shutil.which", lambda _name: None)
        f = _check_config_state()
        assert f.severity == "fail"
        assert "binary not on PATH" in f.title

    def test_binary_only_warns(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        monkeypatch.setattr("shutil.which", lambda _name: "/fake/winpodx")
        f = _check_config_state()
        assert f.severity == "warn"
        assert "config missing" in f.title

    def test_both_present_returns_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        Config().save()
        monkeypatch.setattr("shutil.which", lambda _name: "/fake/winpodx")
        f = _check_config_state()
        assert f.severity == "ok"


class TestKvmCheck:
    def test_present_returns_ok(self, monkeypatch):
        monkeypatch.setattr("pathlib.Path.exists", lambda self: str(self) == "/dev/kvm")
        f = _check_kvm()
        assert f.severity == "ok"

    def test_missing_returns_fail(self, monkeypatch):
        monkeypatch.setattr("pathlib.Path.exists", lambda self: False)
        f = _check_kvm()
        assert f.severity == "fail"


class TestCheckFreerdp:
    """#546: warn (not fail) on old FreeRDP 3.x with broken RAIL window mapping."""

    def _patch(self, monkeypatch, *, found=True, version="3.5.1"):
        monkeypatch.setattr(
            "winpodx.utils.deps.check_freerdp",
            lambda: DepCheck(name="xfreerdp", found=found, path="/usr/bin/xfreerdp3"),
        )
        # doctor consumes the launcher's single shared probe (#785), so stub
        # that rather than re-stubbing subprocess here.
        parsed = tuple(int(p) for p in version.split(".")) if version else None
        monkeypatch.setattr("winpodx.core.rdp.freerdp_version", lambda: parsed)

    def test_old_3x_warns(self, monkeypatch):
        self._patch(monkeypatch, version="3.5.1")
        f = _check_freerdp()
        assert f.severity == "warn"
        assert "546" in f.title and "3.5.1" in f.title

    def test_floor_version_is_ok(self, monkeypatch):
        self._patch(monkeypatch, version="3.6.0")
        assert _check_freerdp().severity == "ok"

    def test_newer_3x_is_ok(self, monkeypatch):
        self._patch(monkeypatch, version="3.10.2")
        assert _check_freerdp().severity == "ok"

    def test_unparseable_version_is_ok(self, monkeypatch):
        # No version string -> can't judge -> don't warn (binary exists).
        self._patch(monkeypatch, version="")
        assert _check_freerdp().severity == "ok"

    def test_missing_fails(self, monkeypatch):
        self._patch(monkeypatch, found=False)
        assert _check_freerdp().severity == "fail"


class TestCheckRootlessSubid:
    """#580: rootless podman needs /etc/subuid + /etc/subgid for the user."""

    def _state(self, **kw):
        base = {"subuid_configured": True, "subgid_configured": True}
        base.update(kw)
        return SimpleNamespace(**base)

    def _run(self, monkeypatch, *, backend="podman", state=None):
        from winpodx.cli.doctor import _check_rootless_subid

        monkeypatch.setattr(
            "winpodx.core.config.Config.load",
            classmethod(lambda cls: SimpleNamespace(pod=SimpleNamespace(backend=backend))),
        )
        if state is not None:
            monkeypatch.setattr("winpodx.setup_wizard.host_state.detect_host_state", lambda: state)
        return _check_rootless_subid()

    def test_skipped_for_docker_backend(self, monkeypatch):
        assert self._run(monkeypatch, backend="docker") is None

    def test_ok_when_configured(self, monkeypatch):
        f = self._run(monkeypatch, state=self._state())
        assert f.severity == "ok"

    def test_fails_when_subuid_missing(self, monkeypatch):
        f = self._run(monkeypatch, state=self._state(subuid_configured=False))
        assert f.severity == "fail"
        assert "/etc/subuid" in f.title
        assert "setup-host" in f.suggestion


class TestCheckComposeProvider:
    """#753: podman needs a compose provider (podman-compose or the `podman
    compose` plugin) to create the Windows container. Without one, container
    creation silently no-ops and only surfaces later as a cryptic 'no such
    container' from `pod wait-ready`."""

    def _run(self, monkeypatch, *, backend="podman"):
        from winpodx.cli.doctor import _check_compose_provider

        monkeypatch.setattr(
            "winpodx.core.config.Config.load",
            classmethod(lambda cls: SimpleNamespace(pod=SimpleNamespace(backend=backend))),
        )
        return _check_compose_provider()

    def test_skipped_for_docker_backend(self, monkeypatch):
        # No subprocess/shutil probe at all for non-podman backends.
        assert self._run(monkeypatch, backend="docker") is None

    def test_skipped_for_manual_backend(self, monkeypatch):
        assert self._run(monkeypatch, backend="manual") is None

    def test_ok_when_podman_compose_on_path(self, monkeypatch):
        def _which(name):
            return "/usr/bin/podman-compose" if name == "podman-compose" else None

        monkeypatch.setattr("shutil.which", _which)
        f = self._run(monkeypatch)
        assert f.severity == "ok"
        assert "podman-compose" in f.title

    def test_ok_and_notes_location_when_found_off_path(self, monkeypatch):
        # #765/#725: a Homebrew-installed podman-compose off $PATH must still
        # be an "ok" Finding, and must say *where* it was found so a user
        # debugging the tray Pod>Start no-op sees it wasn't a plain PATH hit.
        monkeypatch.setattr("shutil.which", lambda _name: None)
        monkeypatch.setattr(
            "winpodx.utils.deps.find_podman_compose",
            lambda: "/home/linuxbrew/.linuxbrew/bin/podman-compose",
        )
        f = self._run(monkeypatch)
        assert f.severity == "ok"
        assert "podman-compose" in f.title
        assert "/home/linuxbrew/.linuxbrew/bin" in f.title

    def test_plugin_without_podman_compose_does_not_satisfy_backend(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda _name: None)
        monkeypatch.setattr("subprocess.run", lambda *a, **k: SimpleNamespace(returncode=0))
        f = self._run(monkeypatch)
        assert f.severity == "warn"
        assert "compose provider" in f.title

    def test_warns_when_no_compose_provider(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda _name: None)

        def _boom(*a, **k):
            raise FileNotFoundError("podman not found")

        monkeypatch.setattr("subprocess.run", _boom)
        f = self._run(monkeypatch)
        assert f.severity == "warn"
        assert "compose provider" in f.title
        assert "podman-compose" in f.suggestion


class TestCheckHostPorts:
    """#754: winpodx's required host ports already held by something else."""

    def _run(self, monkeypatch, *, backend="podman", running=False, conflicts=None):
        from winpodx.cli.doctor import _check_host_ports

        monkeypatch.setattr(
            "winpodx.core.config.Config.load",
            classmethod(lambda cls: SimpleNamespace(pod=SimpleNamespace(backend=backend))),
        )
        monkeypatch.setattr(doctor, "_pod_running", lambda cfg: running)
        if conflicts is not None:
            monkeypatch.setattr("winpodx.core.pod.ports.check_host_ports", lambda cfg: conflicts)
        return _check_host_ports()

    def test_skipped_for_manual_backend(self, monkeypatch):
        assert self._run(monkeypatch, backend="manual") is None

    def test_ok_when_pod_already_running(self, monkeypatch):
        f = self._run(monkeypatch, running=True)
        assert f.severity == "ok"
        assert "held by winpodx itself" in f.title

    def test_ok_when_no_conflicts(self, monkeypatch):
        f = self._run(monkeypatch, running=False, conflicts=[])
        assert f.severity == "ok"

    def test_warn_on_conflicts(self, monkeypatch):
        from winpodx.core.pod.ports import PortConflict

        conflicts = [PortConflict(port=3390, label="RDP", owner="gnome-remote-desktop")]
        f = self._run(monkeypatch, running=False, conflicts=conflicts)
        assert f.severity == "warn"
        assert f.fix_id is None
        assert "3390" in f.detail
        assert f.suggestion


class TestHandleDoctor:
    def test_exits_zero_on_no_fail(self, tmp_path, monkeypatch, capsys):
        """All checks return OK or WARN -> exit 0."""
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        _stub_new_checks(monkeypatch)
        # Stub every check to OK to keep the test independent of host state.
        ok = Finding("ok", "stub")
        for name in (
            "_check_install_source",
            "_check_freerdp",
            "_check_kvm",
            "_check_rootless_subid",
            "_check_compose_provider",
            "_check_host_ports",
            "_check_config_state",
            "_check_pending_setup",
            "_check_autostart_entry",
            "_check_initialized_flag",
        ):
            monkeypatch.setattr(f"winpodx.cli.doctor.{name}", lambda: ok)
        monkeypatch.setattr("winpodx.cli.doctor._check_container_backend", lambda: [ok])
        monkeypatch.setattr("winpodx.cli.doctor._check_container_health", lambda: [ok])
        # _check_x11 takes quick=; stub it separately so the report stays
        # independent of the host's real X11 state.
        monkeypatch.setattr("winpodx.cli.doctor._check_x11", lambda quick=False: ok)

        handle_doctor(argparse.Namespace())  # no sys.exit -> success
        out = capsys.readouterr().out
        assert "all checks passed" in out

    def test_exits_one_on_fail(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        _stub_new_checks(monkeypatch)
        fail = Finding("fail", "stub fail", suggestion="do something")
        ok = Finding("ok", "stub ok")
        for name in (
            "_check_install_source",
            "_check_freerdp",
            "_check_kvm",
            "_check_rootless_subid",
            "_check_compose_provider",
            "_check_host_ports",
            "_check_config_state",
            "_check_pending_setup",
            "_check_autostart_entry",
            "_check_initialized_flag",
        ):
            monkeypatch.setattr(f"winpodx.cli.doctor.{name}", lambda: fail)
        monkeypatch.setattr("winpodx.cli.doctor._check_container_backend", lambda: [ok])
        monkeypatch.setattr("winpodx.cli.doctor._check_container_health", lambda: [ok])
        monkeypatch.setattr("winpodx.cli.doctor._check_x11", lambda quick=False: ok)

        with pytest.raises(SystemExit) as exc:
            handle_doctor(argparse.Namespace())
        assert exc.value.code == 1


# -----------------------------------------------------------------------
# 0.6.0 item K: --fix auto-remediation.
# -----------------------------------------------------------------------


def _ns(**kw):
    base = {"json": False, "quick": False, "fix": False}
    base.update(kw)
    return argparse.Namespace(**base)


class TestFindingFixId:
    def test_fix_id_defaults_none(self):
        assert Finding("ok", "x").fix_id is None
        assert Finding("warn", "x", fix_id="stale_locks").fix_id == "stale_locks"


class TestFixerRegistry:
    def test_every_emitted_fix_id_has_fixer_and_reprobe(self):
        emitted = {"stale_locks", "missing_desktop_entries", "dead_agent", "oem_drift"}
        assert emitted <= set(doctor._FIXERS)
        assert emitted <= set(doctor._REPROBES)

    def test_registered_callables(self):
        for fn in doctor._FIXERS.values():
            assert callable(fn)
        for fn in doctor._REPROBES.values():
            assert callable(fn)


def _seed_run_dir(monkeypatch, tmp_path, files):
    """Point data_dir() at tmp_path and write the given {name: pid} cprocs."""
    monkeypatch.setattr("winpodx.utils.paths.data_dir", lambda: tmp_path)
    run = tmp_path / "run"
    run.mkdir(parents=True, exist_ok=True)
    for name, pid in files.items():
        (run / name).write_text(str(pid), encoding="utf-8")
    return run


class TestStaleLockFixer:
    def test_dead_vs_live_pid_detection(self, monkeypatch, tmp_path):
        run = _seed_run_dir(monkeypatch, tmp_path, {"dead.cproc": 999999, "live.cproc": 1234})
        monkeypatch.setattr("winpodx.core.process.is_freerdp_pid", lambda pid: pid == 1234)
        dead = doctor._dead_lock_files()
        assert {p.name for p in dead} == {"dead.cproc"}
        assert (run / "live.cproc").exists()

    def test_fix_purges_only_dead(self, monkeypatch, tmp_path):
        run = _seed_run_dir(monkeypatch, tmp_path, {"dead.cproc": 999999, "live.cproc": 1234})
        monkeypatch.setattr("winpodx.core.process.is_freerdp_pid", lambda pid: pid == 1234)
        ok, msg = doctor._fix_stale_locks()
        assert ok
        assert "purged 1" in msg
        assert not (run / "dead.cproc").exists()
        assert (run / "live.cproc").exists()

    def test_fix_idempotent_noop_when_clean(self, monkeypatch, tmp_path):
        _seed_run_dir(monkeypatch, tmp_path, {"live.cproc": 1234})
        monkeypatch.setattr("winpodx.core.process.is_freerdp_pid", lambda pid: True)
        ok, msg = doctor._fix_stale_locks()
        assert ok
        assert "no stale lock files" in msg

    def test_check_flags_dead_with_fix_id(self, monkeypatch, tmp_path):
        _seed_run_dir(monkeypatch, tmp_path, {"dead.cproc": 999999})
        monkeypatch.setattr("winpodx.core.process.is_freerdp_pid", lambda pid: False)
        f = doctor._check_stale_locks()
        assert f.severity == "warn"
        assert f.fix_id == "stale_locks"

    def test_check_ok_when_no_run_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr("winpodx.utils.paths.data_dir", lambda: tmp_path)
        f = doctor._check_stale_locks()
        assert f.severity == "ok"


class _FakeApp:
    def __init__(self, name, mime_types=None, hidden=False):
        self.name = name
        self.full_name = name
        self.mime_types = mime_types or []
        self.hidden = hidden


class _ExistsPath:
    def __init__(self, exists):
        self._exists = exists

    def exists(self):
        return self._exists


class TestMissingDesktopEntryFixer:
    def test_detects_missing(self, monkeypatch):
        apps = [_FakeApp("alpha"), _FakeApp("beta")]
        monkeypatch.setattr("winpodx.core.app.list_available_apps", lambda: apps)
        present = {"alpha"}
        monkeypatch.setattr(
            doctor, "_desktop_entry_path", lambda app: _ExistsPath(app.name in present)
        )
        missing = doctor._apps_missing_desktop_entries()
        assert [a.name for a in missing] == ["beta"]

    def test_hidden_apps_not_flagged_missing(self, monkeypatch):
        """A hidden app legitimately has no .desktop entry; doctor must not
        report it as missing (which --fix would re-register = un-hide) (#535)."""
        apps = [_FakeApp("alpha"), _FakeApp("hiddenapp", hidden=True)]
        monkeypatch.setattr("winpodx.core.app.list_available_apps", lambda: apps)
        # neither has a .desktop on disk
        monkeypatch.setattr(doctor, "_desktop_entry_path", lambda app: _ExistsPath(False))
        missing = doctor._apps_missing_desktop_entries()
        assert [a.name for a in missing] == ["alpha"]  # hidden one skipped

    def test_fix_reregisters_without_registering_mime_types(self, monkeypatch):
        apps = [_FakeApp("beta", mime_types=["text/plain"])]
        monkeypatch.setattr("winpodx.core.app.list_available_apps", lambda: apps)
        monkeypatch.setattr(doctor, "_desktop_entry_path", lambda app: _ExistsPath(False))
        monkeypatch.setattr(doctor, "_desktop_shortcut_missing", lambda: False)
        installed = []
        mime_registered = []
        monkeypatch.setattr(
            "winpodx.desktop.entry.install_desktop_entry",
            lambda app: installed.append(app.name),
        )
        monkeypatch.setattr(
            "winpodx.desktop.mime.register_mime_types",
            lambda app: mime_registered.append(app.name),
        )
        monkeypatch.setattr("winpodx.desktop.icons.update_icon_cache", lambda: None)
        ok, msg = doctor._fix_missing_desktop_entries()
        assert ok
        assert installed == ["beta"]
        assert mime_registered == []
        assert "re-registered 1" in msg

    def test_fix_noop_when_all_present(self, monkeypatch):
        monkeypatch.setattr("winpodx.core.app.list_available_apps", lambda: [_FakeApp("alpha")])
        monkeypatch.setattr(doctor, "_desktop_entry_path", lambda app: _ExistsPath(True))
        monkeypatch.setattr(doctor, "_desktop_shortcut_missing", lambda: False)
        called = []
        monkeypatch.setattr(
            "winpodx.desktop.entry.install_desktop_entry",
            lambda app: called.append(app.name),
        )
        ok, msg = doctor._fix_missing_desktop_entries()
        assert ok
        assert called == []
        assert "no missing desktop entries" in msg

    def test_check_flags_with_fix_id(self, monkeypatch):
        monkeypatch.setattr(doctor, "_apps_missing_desktop_entries", lambda: [_FakeApp("beta")])
        monkeypatch.setattr(doctor, "_desktop_shortcut_missing", lambda: False)
        f = doctor._check_missing_desktop_entries()
        assert f.severity == "warn"
        assert f.fix_id == "missing_desktop_entries"

    # #769: the "Windows Desktop" launcher shortcut is tracked by the same
    # check/fixer pair, independent of per-app entries.

    # #779: an entry written before the fix carries a bare ``Exec=winpodx``
    # that stripped-PATH launchers can't resolve. Same check/fixer repairs it.

    def test_detects_bare_exec_entry(self, tmp_path, monkeypatch):
        entries = {}
        programs = (
            ("alpha", '"/home/u/AppImages/WinPodX Desktop.AppImage"'),
            ("beta", "winpodx"),
        )
        for name, program in programs:
            f = tmp_path / f"winpodx-{name}.desktop"
            f.write_text(f"[Desktop Entry]\nExec={program} app run {name} %u\n")
            entries[name] = f
        monkeypatch.setattr(
            "winpodx.core.app.list_available_apps", lambda: [_FakeApp("alpha"), _FakeApp("beta")]
        )
        monkeypatch.setattr(doctor, "_desktop_entry_path", lambda app: entries[app.name])
        monkeypatch.setattr("winpodx.desktop.entry._winpodx_exe", lambda: "/usr/bin/winpodx")

        stale = doctor._apps_with_bare_exec()
        assert [a.name for a in stale] == ["beta"]

    def test_bare_exec_not_flagged_when_no_absolute_path_available(self, tmp_path, monkeypatch):
        # Nothing to upgrade to -> don't nag about an entry we can't improve.
        f = tmp_path / "winpodx-beta.desktop"
        f.write_text("[Desktop Entry]\nExec=winpodx app run beta %u\n")
        monkeypatch.setattr("winpodx.core.app.list_available_apps", lambda: [_FakeApp("beta")])
        monkeypatch.setattr(doctor, "_desktop_entry_path", lambda app: f)
        monkeypatch.setattr("winpodx.desktop.entry._winpodx_exe", lambda: "winpodx")

        assert doctor._apps_with_bare_exec() == []

    def test_fix_rewrites_bare_exec_entry(self, monkeypatch):
        monkeypatch.setattr(doctor, "_apps_missing_desktop_entries", lambda: [])
        monkeypatch.setattr(doctor, "_apps_with_bare_exec", lambda: [_FakeApp("beta")])
        monkeypatch.setattr(doctor, "_desktop_shortcut_missing", lambda: False)
        installed = []
        monkeypatch.setattr(
            "winpodx.desktop.entry.install_desktop_entry",
            lambda app: installed.append(app.name),
        )
        monkeypatch.setattr("winpodx.desktop.mime.register_mime_types", lambda app: None)
        monkeypatch.setattr("winpodx.desktop.icons.update_icon_cache", lambda: None)

        ok, msg = doctor._fix_missing_desktop_entries()
        assert ok
        assert installed == ["beta"]

    def test_shortcut_with_bare_exec_needs_install(self, tmp_path, monkeypatch):
        from winpodx.desktop.entry import DESKTOP_SHORTCUT_STEM

        apps_dir = tmp_path / "applications"
        apps_dir.mkdir()
        (apps_dir / f"{DESKTOP_SHORTCUT_STEM}.desktop").write_text(
            "[Desktop Entry]\nExec=winpodx app run desktop\n"
        )
        monkeypatch.setattr("winpodx.utils.paths.applications_dir", lambda: apps_dir)
        monkeypatch.setattr("winpodx.desktop.entry._winpodx_exe", lambda: "/usr/bin/winpodx")

        assert doctor._desktop_shortcut_missing() is True

    def test_shortcut_with_quoted_absolute_exec_needs_no_repair(self, tmp_path, monkeypatch):
        from winpodx.desktop.entry import DESKTOP_SHORTCUT_STEM

        path = tmp_path / f"{DESKTOP_SHORTCUT_STEM}.desktop"
        program = "/home/u/WinPodX Desktop.AppImage"
        path.write_text(f'[Desktop Entry]\nExec="{program}" app run desktop\n')
        monkeypatch.setattr("winpodx.utils.paths.applications_dir", lambda: tmp_path)
        monkeypatch.setattr("winpodx.desktop.entry._winpodx_exe", lambda: "/usr/bin/winpodx")

        assert doctor._entry_exec_program(path) == program
        assert doctor._desktop_shortcut_missing() is False

    def test_check_flags_shortcut_missing_alone(self, monkeypatch):
        # No apps missing, but the shortcut itself is gone -> still a warn.
        monkeypatch.setattr(doctor, "_apps_missing_desktop_entries", lambda: [])
        monkeypatch.setattr(doctor, "_desktop_shortcut_missing", lambda: True)
        f = doctor._check_missing_desktop_entries()
        assert f.severity == "warn"
        assert f.fix_id == "missing_desktop_entries"
        assert "shortcut" in f.title

    def test_check_ok_when_apps_and_shortcut_present(self, monkeypatch):
        monkeypatch.setattr(doctor, "_apps_missing_desktop_entries", lambda: [])
        monkeypatch.setattr(doctor, "_desktop_shortcut_missing", lambda: False)
        f = doctor._check_missing_desktop_entries()
        assert f.severity == "ok"

    def test_fix_installs_missing_shortcut(self, monkeypatch):
        # All app entries present, only the shortcut needs re-installing.
        monkeypatch.setattr("winpodx.core.app.list_available_apps", lambda: [_FakeApp("alpha")])
        monkeypatch.setattr(doctor, "_desktop_entry_path", lambda app: _ExistsPath(True))
        monkeypatch.setattr(doctor, "_desktop_shortcut_missing", lambda: True)
        shortcut_calls = []
        monkeypatch.setattr(
            "winpodx.desktop.entry.install_desktop_shortcut",
            lambda: shortcut_calls.append(1),
        )
        monkeypatch.setattr("winpodx.desktop.icons.update_icon_cache", lambda: None)
        ok, msg = doctor._fix_missing_desktop_entries()
        assert ok
        assert shortcut_calls == [1]
        assert "desktop shortcut" in msg


class TestDeadAgentFixer:
    """--fix must DISPATCH to the keep-alive kick; the guest call is mocked."""

    def test_dispatches_keepalive_kick(self, monkeypatch):
        cfg = argparse.Namespace(pod=argparse.Namespace(backend="podman"))
        monkeypatch.setattr("winpodx.core.config.Config.load", staticmethod(lambda: cfg))
        calls = {}

        def fake_transport(c, ps, *, timeout=60, description=""):
            calls["ps"] = ps
            return Finding("ok", "x")  # any object; result unused

        monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", fake_transport)
        monkeypatch.setattr("winpodx.core.guest_sync._wait_agent_back", lambda c, **kw: True)
        ok, msg = doctor._fix_dead_agent()
        assert ok
        assert "WinpodxAgentKeepAlive" in calls["ps"]
        assert "Start-ScheduledTask" in calls["ps"]

    def test_reports_still_down_when_health_never_returns(self, monkeypatch):
        cfg = argparse.Namespace(pod=argparse.Namespace(backend="podman"))
        monkeypatch.setattr("winpodx.core.config.Config.load", staticmethod(lambda: cfg))
        monkeypatch.setattr(
            "winpodx.core.windows_exec.run_via_transport",
            lambda c, ps, **kw: Finding("ok", "x"),
        )
        monkeypatch.setattr("winpodx.core.guest_sync._wait_agent_back", lambda c, **kw: False)
        ok, _ = doctor._fix_dead_agent()
        assert not ok


def _patch_oem_versions(
    monkeypatch: pytest.MonkeyPatch,
    guest: GuestVersion,
    host: GuestVersion,
) -> None:
    cfg = argparse.Namespace(pod=argparse.Namespace(backend="podman"))
    monkeypatch.setattr("winpodx.core.config.Config.load", staticmethod(lambda: cfg))
    monkeypatch.setattr(doctor, "_pod_running", lambda _cfg: True)
    monkeypatch.setattr("winpodx.core.guest_sync.read_guest_version", lambda _cfg: guest)
    monkeypatch.setattr("winpodx.core.guest_sync.host_version", lambda: host)


class TestOemDriftCheck:
    def test_winpodx_version_change_is_not_oem_drift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_oem_versions(
            monkeypatch,
            GuestVersion(winpodx="0.10.3", oem_bundle="44"),
            GuestVersion(winpodx="0.10.4", oem_bundle="44"),
        )

        finding = doctor._check_oem_drift()

        assert finding.severity == "ok"

    def test_oem_bundle_change_reports_drift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_oem_versions(
            monkeypatch,
            GuestVersion(winpodx="0.10.4", oem_bundle="43"),
            GuestVersion(winpodx="0.10.4", oem_bundle="44"),
        )

        finding = doctor._check_oem_drift()

        assert finding.severity == "warn"
        assert finding.fix_id == "oem_drift"

    def test_both_version_changes_report_oem_drift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_oem_versions(
            monkeypatch,
            GuestVersion(winpodx="0.10.3", oem_bundle="43"),
            GuestVersion(winpodx="0.10.4", oem_bundle="44"),
        )

        finding = doctor._check_oem_drift()

        assert finding.severity == "warn"
        assert finding.fix_id == "oem_drift"


class TestOemDriftFixer:
    """--fix must DISPATCH to guest_sync.maybe_autosync; the call is mocked."""

    def test_dispatches_maybe_autosync(self, monkeypatch):
        cfg = argparse.Namespace(pod=argparse.Namespace(backend="podman"))
        monkeypatch.setattr("winpodx.core.config.Config.load", staticmethod(lambda: cfg))
        calls = {}

        def fake_autosync(c):
            calls["cfg"] = c
            return True

        monkeypatch.setattr("winpodx.core.guest_sync.maybe_autosync", fake_autosync)
        ok, msg = doctor._fix_oem_drift()
        assert ok
        assert calls["cfg"] is cfg
        assert "synced" in msg

    def test_reports_already_current(self, monkeypatch):
        cfg = argparse.Namespace(pod=argparse.Namespace(backend="podman"))
        monkeypatch.setattr("winpodx.core.config.Config.load", staticmethod(lambda: cfg))
        monkeypatch.setattr("winpodx.core.guest_sync.maybe_autosync", lambda c: False)
        ok, msg = doctor._fix_oem_drift()
        assert ok
        assert "already current" in msg


def _all_ok_legacy(monkeypatch):
    monkeypatch.setattr(doctor, "_check_install_source", lambda: Finding("ok", "src"))
    monkeypatch.setattr(doctor, "_check_preflight", lambda: [])
    monkeypatch.setattr(doctor, "_check_freerdp", lambda: Finding("ok", "frdp"))
    monkeypatch.setattr(doctor, "_check_x11", lambda quick=False: Finding("ok", "x11"))
    monkeypatch.setattr(doctor, "_check_kvm", lambda: Finding("ok", "kvm"))
    monkeypatch.setattr(doctor, "_check_container_backend", lambda: [Finding("ok", "be")])
    # Stub the rootless subuid/subgid probe so the "all OK" path is independent
    # of host /etc/subuid state. Hermetic build sandboxes (e.g. nix, #659) have
    # no UID/GID mappings, so the real probe returns FAIL there -> handle_doctor
    # sys.exit(1) -> these tests spuriously error and block the build.
    monkeypatch.setattr(doctor, "_check_rootless_subid", lambda: Finding("ok", "subid"))
    monkeypatch.setattr(doctor, "_check_compose_provider", lambda: Finding("ok", "compose"))
    monkeypatch.setattr(doctor, "_check_host_ports", lambda: Finding("ok", "ports"))
    monkeypatch.setattr(doctor, "_check_config_state", lambda: Finding("ok", "cfg"))
    monkeypatch.setattr(doctor, "_check_pending_setup", lambda: Finding("ok", "pending"))
    monkeypatch.setattr(doctor, "_check_autostart_entry", lambda: Finding("ok", "auto"))
    monkeypatch.setattr(doctor, "_check_initialized_flag", lambda: Finding("ok", "init"))
    monkeypatch.setattr(doctor, "_check_container_health", lambda: [])
    monkeypatch.setattr(doctor, "_check_agent_health", lambda: None)
    monkeypatch.setattr(doctor, "_check_oem_drift", lambda: None)
    monkeypatch.setattr(doctor, "_check_missing_desktop_entries", lambda: Finding("ok", "e"))


class TestHandleDoctorFix:
    def test_fix_dispatches_registered_fixer(self, capsys, monkeypatch):
        _all_ok_legacy(monkeypatch)
        monkeypatch.setattr(
            doctor,
            "_check_stale_locks",
            lambda: Finding("warn", "stale", fix_id="stale_locks"),
        )
        dispatched = []
        monkeypatch.setitem(
            doctor._FIXERS,
            "stale_locks",
            lambda: dispatched.append(1) or (True, "purged 1"),
        )
        monkeypatch.setitem(doctor._REPROBES, "stale_locks", lambda: Finding("ok", "clean"))
        handle_doctor(_ns(fix=True))
        out = capsys.readouterr().out
        assert dispatched == [1]
        assert "[fixed]" in out

    def test_fix_reports_no_autofix_for_unknown(self, capsys, monkeypatch):
        _all_ok_legacy(monkeypatch)
        monkeypatch.setattr(doctor, "_check_stale_locks", lambda: Finding("ok", "locks"))
        # A warn with NO fix_id -> "no auto-fix available".
        monkeypatch.setattr(doctor, "_check_freerdp", lambda: Finding("warn", "frdp slow"))
        handle_doctor(_ns(fix=True))
        out = capsys.readouterr().out
        assert "no auto-fix available" in out

    def test_fix_still_failing_keeps_exit_1(self, monkeypatch):
        _all_ok_legacy(monkeypatch)
        monkeypatch.setattr(
            doctor,
            "_check_stale_locks",
            lambda: Finding("fail", "broken", fix_id="stale_locks"),
        )
        monkeypatch.setitem(doctor._FIXERS, "stale_locks", lambda: (False, "could not fix"))
        monkeypatch.setitem(
            doctor._REPROBES, "stale_locks", lambda: Finding("fail", "still broken")
        )
        with pytest.raises(SystemExit) as exc:
            handle_doctor(_ns(fix=True))
        assert exc.value.code == 1


def test_missing_x11_is_advisory_and_does_not_fail_a_healthy_install(monkeypatch, capsys):
    import json

    actual_check = doctor._check_x11
    _all_ok_legacy(monkeypatch)
    monkeypatch.setattr(doctor, "_check_x11", actual_check)
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
        monkeypatch.delenv(name, raising=False)

    handle_doctor(_ns(quick=True, json=True))

    findings = json.loads(capsys.readouterr().out)
    assert [
        (finding["severity"], finding["fix_id"])
        for finding in findings
        if finding["severity"] != "ok"
    ] == [("warn", None)]


class TestRemotePod:
    """Remote pod (``pod.ssh_host``): pod-host checks replace the local ones."""

    def _cfg(self, **pod):
        from winpodx.core.config import Config

        cfg = Config()
        cfg.pod.backend = "podman"
        cfg.pod.ssh_host = "pods@example.com"
        for key, value in pod.items():
            setattr(cfg.pod, key, value)
        cfg.pod.__post_init__()
        return cfg

    def _facts(self, **overrides):
        from winpodx.core.pod.remote import RemoteFacts

        base = dict(
            home="/srv/pods",
            uid=1001,
            machine="x86_64",
            kernel="6.8.0",
            mem_total_kb=32 * 1024**2,
            cpu_count=8,
            load1=0.5,
            cpu_flags=frozenset({"vmx"}),
            cpu_vendor="intel",
            clocksource="tsc",
            virtualization=True,
            dev_kvm_present=True,
            dev_kvm_readable=True,
            nested_kvm=True,
            has_ss=True,
        )
        base.update(overrides)
        return RemoteFacts(**base)

    def _remote(self, monkeypatch, cfg):
        from winpodx.core.pod import remote

        monkeypatch.setattr("winpodx.core.config.Config.load", classmethod(lambda cls: cfg))
        monkeypatch.setattr(remote, "_agent_has_identities", lambda: True)
        return remote

    def test_unreachable_pod_host_is_one_failure_with_the_ssh_hint(self, monkeypatch):
        import subprocess

        remote = self._remote(monkeypatch, self._cfg())
        monkeypatch.setattr(remote, "facts", lambda _c: None)
        stderr = (
            "Error: unable to connect to Podman socket: knownhosts: /nope:53: "
            "ssh: unknown key algorithm: ssh-mldsa44-ed25519"
        )
        monkeypatch.setattr(
            remote,
            "run_ssh",
            lambda *a, **k: subprocess.CompletedProcess([], 255, "", stderr),
        )
        findings = doctor._check_remote_pod()
        assert len(findings) == 1
        assert findings[0].severity == "fail"
        assert "pods@example.com not reachable" in findings[0].title
        assert "ssh-keygen -R" in findings[0].detail

    def test_reachable_pod_host_reports_identity_remote_client_and_idle_tunnel(self, monkeypatch):
        import subprocess

        remote = self._remote(monkeypatch, self._cfg())
        monkeypatch.setattr(remote, "facts", lambda _c: self._facts())
        monkeypatch.setattr(remote, "ssh_identity", lambda _c: "/keys/pod")
        monkeypatch.setattr(doctor.shutil, "which", lambda _n: "/usr/bin/podman")
        seen: dict[str, object] = {}

        def fake_run(argv, **kwargs):
            seen["env"] = kwargs.get("env")
            return subprocess.CompletedProcess(argv, 0, "abc\n", "")

        monkeypatch.setattr(doctor.subprocess, "run", fake_run)
        monkeypatch.setattr(doctor, "_pod_running", lambda cfg: False)
        findings = doctor._check_remote_pod()
        assert [f.severity for f in findings] == ["ok", "ok", "ok"]
        assert "reachable" in findings[0].title
        assert findings[1].title.endswith("/keys/pod")
        assert "remote client" in findings[2].title
        assert seen["env"]["CONTAINER_HOST"] == "ssh://pods@example.com"

    def test_running_pod_without_tunnel_warns_with_the_log_tail(self, monkeypatch, tmp_path):
        import os

        from winpodx.core.pod import tunnel

        remote = self._remote(monkeypatch, self._cfg())
        monkeypatch.setattr(remote, "facts", lambda _c: self._facts())
        monkeypatch.setattr(remote, "ssh_identity", lambda _c: None)
        monkeypatch.setattr(doctor.shutil, "which", lambda _n: None)
        monkeypatch.setattr(doctor, "_pod_running", lambda cfg: True)
        monkeypatch.setattr(tunnel, "tunnel_alive", lambda cfg: False)
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        tunnel.log_file(self._cfg()).parent.mkdir(parents=True, exist_ok=True)
        tunnel.log_file(self._cfg()).write_text("bind: Address already in use\n")
        findings = doctor._check_remote_pod()
        warn = findings[-1]
        assert warn.severity == "warn" and "tunnel is not up" in warn.title
        assert "Address already in use" in warn.detail
        monkeypatch.setattr(tunnel, "tunnel_alive", lambda cfg: True)
        assert doctor._check_remote_pod()[-1].severity == "ok"
        assert os.environ.get("XDG_STATE_HOME") == str(tmp_path)

    def test_kvm_check_reads_the_pod_host(self, monkeypatch):
        remote = self._remote(monkeypatch, self._cfg())
        monkeypatch.setattr(remote, "facts", lambda _c: self._facts(dev_kvm_present=False))
        f = _check_kvm()
        assert f.severity == "fail" and "pod host pods@example.com" in f.title
        monkeypatch.setattr(remote, "facts", lambda _c: self._facts())
        assert _check_kvm().severity == "ok"
