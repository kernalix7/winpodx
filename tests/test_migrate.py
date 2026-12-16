# SPDX-License-Identifier: MIT
"""Tests for cli.migrate — post-upgrade wizard.

Covers version tuple parsing, installed-version I/O, fresh-install vs
pre-tracker-upgrade detection, release-note selection across a version
range, interactive prompt handling (mocked stdin), and the happy-path
flow through ``run_migrate`` with refresh skipped.
"""

from __future__ import annotations

import argparse
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from winpodx.cli.migrate import (
    _VERSION_NOTES,
    HostVersionStatus,
    _detect_installed_version,
    _print_whats_new,
    _prompt_yes,
    _read_installed_version,
    _version_tuple,
    _write_installed_version,
    get_host_version_status,
    run_migrate,
)

# --- _version_tuple ---


def test_version_tuple_basic():
    assert _version_tuple("0.1.8") == (0, 1, 8)


def test_version_tuple_four_segments():
    assert _version_tuple("1.2.3.4") == (1, 2, 3, 4)


def test_version_tuple_prerelease():
    # Pre-release suffixes ('rc1', '-RTM1', '+dev') keep the leading
    # digits of the mixed segment so the [:3] tuple is complete and
    # equal-compares to the corresponding final release. Migrate's
    # apply-fixes gate uses this — RC builds and final builds share
    # the same apply chain, so they should compare equal under [:3].
    assert _version_tuple("0.1.8rc1") == (0, 1, 8)
    assert _version_tuple("0.3.0-RTM1") == (0, 3, 0)
    assert _version_tuple("0.3.0+dev") == (0, 3, 0)
    # Equal compare for our gating purposes (final == its prereleases
    # at the [:3] level — fine since they share the apply chain).
    assert _version_tuple("0.1.8")[:3] == _version_tuple("0.1.8rc1")[:3]


def test_version_tuple_comparison():
    assert _version_tuple("0.1.7") < _version_tuple("0.1.8")
    assert _version_tuple("0.1.8") < _version_tuple("0.2.0")
    assert _version_tuple("1.0.0") > _version_tuple("0.9.99")


# --- Version marker file I/O ---


def test_write_and_read_installed_version(tmp_path, monkeypatch):
    # Redirect config_dir via a lambda so the helpers use our tmp path.
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _write_installed_version("0.1.8")
    assert (tmp_path / "installed_version.txt").exists()
    assert _read_installed_version() == "0.1.8"


def test_read_installed_version_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    assert _read_installed_version() is None


def test_apps_registered_empty_vs_present(tmp_path, monkeypatch):
    # Reinstall-after-uninstall repopulation guard: a non-purge uninstall wipes
    # the .desktop entries, and _apps_registered() must report that empty state
    # so the "already current" migrate path can re-queue discovery.
    from winpodx.cli.migrate import _apps_registered

    monkeypatch.setattr("winpodx.utils.paths.applications_dir", lambda: tmp_path)
    assert _apps_registered() is False
    (tmp_path / "winpodx-notepad.desktop").write_text("[Desktop Entry]\n", encoding="utf-8")
    assert _apps_registered() is True


def test_read_installed_version_empty_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_text("\n", encoding="utf-8")
    assert _read_installed_version() is None


def test_read_installed_version_strips_whitespace(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_text("  0.1.8  \n", encoding="utf-8")
    assert _read_installed_version() == "0.1.8"


# --- _detect_installed_version ---


def test_detect_returns_none_for_fresh_install(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    # No marker, no config file => treated as fresh install.
    with patch("winpodx.core.config.Config.path", return_value=tmp_path / "noconfig.toml"):
        assert _detect_installed_version() is None


def test_detect_returns_pretracker_when_config_exists(tmp_path, monkeypatch):
    """Config exists but no marker -> user was on 0.1.7 before this command existed."""
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    cfg_path = tmp_path / "winpodx.toml"
    cfg_path.write_text("[rdp]\n", encoding="utf-8")
    with patch("winpodx.core.config.Config.path", return_value=cfg_path):
        assert _detect_installed_version() == "0.1.7"


def test_detect_prefers_marker_over_baseline(tmp_path, monkeypatch):
    """Marker file wins even when config also exists."""
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_text("0.1.9\n", encoding="utf-8")
    cfg_path = tmp_path / "winpodx.toml"
    cfg_path.write_text("[rdp]\n", encoding="utf-8")
    with patch("winpodx.core.config.Config.path", return_value=cfg_path):
        assert _detect_installed_version() == "0.1.9"


# --- _probe_password_sync (v0.2.0.4 false-positive fix) ---


class TestProbePasswordSync:
    """v0.2.0.4: probe must NOT classify boot-time transport errors as drift."""

    def _setup_cfg(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        from winpodx.core.config import Config

        cfg = Config()
        cfg.pod.backend = "podman"
        cfg.rdp.password = "abc123"
        cfg.rdp.user = "User"
        cfg.save()

    def test_transport_reset_not_classified_as_drift(self, tmp_path, monkeypatch, capsys):
        """rc=147 ERRCONNECT_CONNECT_TRANSPORT_FAILED on still-booting guest must
        produce 'probe inconclusive', not the 'cfg.password does not match'
        warning. Reproduces the v0.2.0.3 bogus-warning bug."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _probe_password_sync
        from winpodx.core.pod import PodState
        from winpodx.core.windows_exec import WindowsExecError

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.wait_for_windows_responsive", return_value=True),
            patch("winpodx.core.windows_exec.run_in_windows") as mock_run,
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)
            mock_run.side_effect = WindowsExecError(
                "No result file written (FreeRDP rc=147). stderr tail: "
                "'ERRCONNECT_CONNECT_TRANSPORT_FAILED [0x0002000D] ... "
                "Connection reset by peer'"
            )

            _probe_password_sync(non_interactive=True)

        out = capsys.readouterr().out
        assert "does not match" not in out, "transport reset must not surface drift warning"
        assert "probe inconclusive" in out

    def test_genuine_auth_failure_classified_as_drift(self, tmp_path, monkeypatch, capsys):
        """An auth-flavored failure must still trigger the sync-password warning."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _probe_password_sync
        from winpodx.core.pod import PodState
        from winpodx.core.windows_exec import WindowsExecError

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.wait_for_windows_responsive", return_value=True),
            patch("winpodx.core.windows_exec.run_in_windows") as mock_run,
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)
            mock_run.side_effect = WindowsExecError(
                "FreeRDP authentication failed: STATUS_LOGON_FAILURE 0xC000006D"
            )

            _probe_password_sync(non_interactive=True)

        out = capsys.readouterr().out
        assert "does not match" in out, "real auth failure must surface drift warning"
        assert "sync-password" in out

    def test_probe_skipped_when_guest_not_responsive(self, tmp_path, monkeypatch, capsys):
        """Guest still booting → probe deferred, no false alarm."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _probe_password_sync
        from winpodx.core.pod import PodState

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.wait_for_windows_responsive", return_value=False),
            patch("winpodx.core.windows_exec.run_in_windows") as mock_run,
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)

            _probe_password_sync(non_interactive=True)

        out = capsys.readouterr().out
        assert "probe deferred" in out
        assert "does not match" not in out
        mock_run.assert_not_called()

    def test_probe_skipped_under_require_agent_env_when_agent_down(
        self, tmp_path, monkeypatch, capsys
    ):
        """v0.4.0 (post-rc1): WINPODX_REQUIRE_AGENT=1 + agent /health
        down -> probe MUST skip without firing FreeRDP. Same rationale
        as the migrate apply gate and discovery gate -- a fresh FreeRDP
        login while install.bat is in-flight kicks the autologon
        session."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _probe_password_sync
        from winpodx.core.pod import PodState
        from winpodx.core.transport.base import HealthStatus

        monkeypatch.setenv("WINPODX_REQUIRE_AGENT", "1")

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.wait_for_windows_responsive", return_value=True),
            patch("winpodx.core.windows_exec.run_in_windows") as mock_run,
            patch("winpodx.core.transport.agent.AgentTransport.health") as mock_health,
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)
            mock_health.return_value = HealthStatus(available=False, detail="connection refused")

            _probe_password_sync(non_interactive=True)

        out = capsys.readouterr().out
        assert "probe deferred" in out
        assert "agent /health not up" in out
        assert not mock_run.called, (
            "FreeRDP MUST NOT fire under WINPODX_REQUIRE_AGENT=1 when agent is down — "
            "would kick install.bat's autologon session"
        )

    def test_probe_agent_only_under_require_agent_even_if_exec_drops(
        self, tmp_path, monkeypatch, capsys
    ):
        """WINPODX_REQUIRE_AGENT=1 must remain agent-only even if the
        agent disappears after /health succeeds. This pins the fresh-install
        race where default dispatch fell back to FreeRDP and kicked the
        autologon session running install.bat.
        """
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _probe_password_sync
        from winpodx.core.pod import PodState
        from winpodx.core.transport.base import HealthStatus, TransportUnavailable

        monkeypatch.setenv("WINPODX_REQUIRE_AGENT", "1")

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.wait_for_windows_responsive") as mock_wait,
            patch("winpodx.core.windows_exec.run_in_windows") as mock_run,
            patch("winpodx.core.transport.agent.AgentTransport.health") as mock_health,
            patch("winpodx.core.transport.agent.AgentTransport.exec") as mock_exec,
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)
            mock_health.return_value = HealthStatus(available=True, detail="ok")
            mock_exec.side_effect = TransportUnavailable("agent dropped after health")

            _probe_password_sync(non_interactive=True)

        out = capsys.readouterr().out
        assert "probe inconclusive" in out
        mock_wait.assert_not_called()
        mock_run.assert_not_called()


# --- _print_whats_new ---


def test_whats_new_covers_range(capsys):
    _print_whats_new("0.1.7", "0.1.8")
    out = capsys.readouterr().out
    assert "0.1.8" in out
    # A known 0.1.8 bullet must appear.
    assert "winpodx app refresh" in out


def test_whats_new_empty_range(capsys):
    # No bullets when neither endpoint covers a release with recorded notes.
    _print_whats_new("0.2.0", "0.2.1")
    out = capsys.readouterr().out
    assert "no user-facing release notes" in out.lower()


def test_whats_new_notes_present_for_current_version():
    """The current-release key in _VERSION_NOTES must be the one documented."""
    assert "0.1.8" in _VERSION_NOTES
    assert len(_VERSION_NOTES["0.1.8"]) >= 3


# --- _prompt_yes ---


def test_prompt_yes_default_accept(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert _prompt_yes("x?", default=True) is True


def test_prompt_yes_default_decline(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert _prompt_yes("x?", default=False) is False


def test_prompt_yes_explicit_y(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert _prompt_yes("x?", default=False) is True


def test_prompt_yes_explicit_no(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "N")
    assert _prompt_yes("x?", default=True) is False


def test_prompt_yes_eof_returns_false(monkeypatch):
    def _raise_eof(_):
        raise EOFError

    monkeypatch.setattr("builtins.input", _raise_eof)
    assert _prompt_yes("x?") is False


# --- run_migrate ---


def _args(no_refresh: bool = True, non_interactive: bool = True) -> argparse.Namespace:
    return argparse.Namespace(no_refresh=no_refresh, non_interactive=non_interactive)


def _stub_guest_apply(monkeypatch) -> None:
    """Neutralise run_migrate()'s guest-apply chain.

    Every helper below talks to the real host, and the apply step lands in
    ``provisioner.ensure_ready()`` -> ``_ensure_pod_running()``, which starts a
    pod and then blocks in the RDP wait loop (provisioner.py:1393-1399) for the
    whole timeout on any machine that actually has podman + FreeRDP installed —
    so the suite hangs locally while passing on a bare CI runner (no deps ->
    ensure_ready bails early). The tests below assert run_migrate's flow control
    only; each helper has its own dedicated tests further down this file.
    """
    for name in (
        "_probe_password_sync",
        "_refresh_compose_for_upgrade",
        "_maybe_auto_migrate_storage",
    ):
        monkeypatch.setattr(f"winpodx.cli.migrate.{name}", lambda *a, **k: None)
    monkeypatch.setattr(
        "winpodx.cli.migrate._apply_runtime_fixes_to_existing_guest", lambda *a, **k: 0
    )


def test_run_migrate_fresh_install_writes_marker(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    with patch("winpodx.core.config.Config.path", return_value=tmp_path / "noconfig.toml"):
        rc = run_migrate(_args())
    assert rc == 0
    assert (tmp_path / "installed_version.txt").exists()
    assert "fresh install" in capsys.readouterr().out.lower()


def test_run_migrate_already_current(tmp_path, monkeypatch, capsys):
    from winpodx import __version__ as current

    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _stub_guest_apply(monkeypatch)
    (tmp_path / "installed_version.txt").write_text(current + "\n", encoding="utf-8")
    rc = run_migrate(_args())
    assert rc == 0
    assert "already current" in capsys.readouterr().out.lower()


@pytest.mark.parametrize("already_current", [False, True])
@pytest.mark.parametrize("stopped", [False, True])
def test_run_migrate_propagates_existing_guest_readiness_failure(
    tmp_path, monkeypatch, capsys, already_current, stopped
):
    from winpodx import __version__
    from winpodx.core.pod import PodState
    from winpodx.core.provisioner import ProvisionError
    from winpodx.utils import pending

    TestApplyRuntimeFixesAgentGate()._setup_cfg(tmp_path, monkeypatch)
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.utils.pending.config_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.cli.migrate._apps_registered", lambda: False)
    installed = __version__ if already_current else "0.2.0"
    (tmp_path / "installed_version.txt").write_text(installed + "\n", encoding="utf-8")
    state = PodState.STOPPED if stopped else PodState.RUNNING
    with (
        patch("winpodx.cli.migrate._probe_password_sync"),
        patch("winpodx.cli.migrate._refresh_compose_for_upgrade"),
        patch("winpodx.cli.migrate._maybe_auto_migrate_storage") as migrate_storage,
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=state)),
        patch("winpodx.core.provisioner.ensure_ready", side_effect=ProvisionError("timeout")),
        patch(
            "winpodx.core.provisioner.finish_provisioning",
            return_value={"wait_ready": "timeout"},
        ),
    ):
        assert run_migrate(_args(no_refresh=False, non_interactive=True)) == 4

    migrate_storage.assert_called_once_with(True)
    assert pending.list_pending() == ["discovery"]
    assert (tmp_path / "installed_version.txt").read_text().strip() == __version__
    assert "Migration complete" not in capsys.readouterr().out


def test_run_migrate_upgrade_skips_refresh_when_flagged(tmp_path, monkeypatch, capsys):
    """Use 0.1.0 as the 'installed' version so the test is robust whether
    or not the current package version has been bumped yet.
    """
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _stub_guest_apply(monkeypatch)
    (tmp_path / "installed_version.txt").write_text("0.1.0\n", encoding="utf-8")
    rc = run_migrate(_args(no_refresh=True, non_interactive=True))
    assert rc == 0
    out = capsys.readouterr().out
    assert "0.1.0" in out
    assert "Skipping app discovery" in out
    # Marker is bumped to current version on completion.
    from winpodx import __version__ as current

    assert (tmp_path / "installed_version.txt").read_text().strip() == current


def test_run_migrate_non_interactive_queues_discovery(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    # isolate the pending file too (add_step writes via pending.config_dir)
    monkeypatch.setattr("winpodx.utils.pending.config_dir", lambda: tmp_path)
    _stub_guest_apply(monkeypatch)
    (tmp_path / "installed_version.txt").write_text("0.1.0\n", encoding="utf-8")
    # no_refresh=False but non_interactive=True -> must not block on input, and
    # must auto-apply the update by queuing discovery for the next launch (#545
    # follow-up: upgrades apply discovery-dependent changes without a manual refresh).
    called = []
    monkeypatch.setattr("builtins.input", lambda _: called.append(True) or "y")
    rc = run_migrate(_args(no_refresh=False, non_interactive=True))
    assert rc == 0
    assert called == []  # input() must never have been called (no prompt)

    from winpodx.utils import pending

    assert "discovery" in pending.list_pending()  # queued → auto-resumes on next launch


# --- L2: marker-file size cap + strict semver regex ---


def test_read_installed_version_accepts_valid(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_text("0.1.8\n", encoding="utf-8")
    assert _read_installed_version() == "0.1.8"


def test_read_installed_version_accepts_prerelease_suffix(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_text("1.2.3rc1\n", encoding="utf-8")
    assert _read_installed_version() == "1.2.3rc1"


def test_read_installed_version_rejects_oversized(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_bytes(b"0.1.8" + b"X" * 1024)
    assert _read_installed_version() is None
    err = capsys.readouterr().err
    assert "exceeds" in err


def test_read_installed_version_rejects_binary_garbage(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_bytes(b"\xff\xfe\x00bad\x01")
    assert _read_installed_version() is None
    err = capsys.readouterr().err
    assert "not valid UTF-8" in err or "not a valid version" in err


def test_read_installed_version_rejects_shell_metachars(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_text("0.1.8; rm -rf /\n", encoding="utf-8")
    assert _read_installed_version() is None
    err = capsys.readouterr().err
    assert "not a valid version" in err


def test_read_installed_version_falls_back_when_invalid(tmp_path, monkeypatch):
    """Invalid marker -> _detect_installed_version returns the pre-tracker baseline
    when a winpodx.toml exists, so the upgrade path still runs."""
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "installed_version.txt").write_text("not-a-version\n", encoding="utf-8")
    # Also create a winpodx.toml so the pre-tracker fallback triggers.
    import winpodx.core.config as cfgmod

    monkeypatch.setattr(cfgmod.Config, "path", classmethod(lambda c: tmp_path / "winpodx.toml"))
    (tmp_path / "winpodx.toml").write_text("[rdp]\nuser = 'x'\n", encoding="utf-8")
    assert _detect_installed_version() == "0.1.7"


# --- _apply_runtime_fixes_to_existing_guest agent gate (v0.4.0) ---


class TestApplyRuntimeFixesAgentGate:
    """v0.4.0 (post-rc1): migrate's apply chain skips entirely when the
    in-guest agent isn't up. Why: dispatch() silently falls back to
    FreerdpTransport when /health doesn't answer, and a fresh FreeRDP
    login KICKS the autologon User session that install.bat is running
    in (rdprrap multi-session isn't loaded yet on first boot, so single-
    session enforcement is in effect). install.bat dies mid-stage and
    setup_done.txt / agent.ps1 staging never lands.
    """

    def _setup_cfg(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        from winpodx.core.config import Config

        cfg = Config()
        cfg.pod.backend = "podman"
        cfg.rdp.password = "abc123"
        cfg.rdp.user = "User"
        cfg.save()

    def test_skips_apply_chain_when_agent_unavailable(self, tmp_path, monkeypatch, capsys):
        """Agent /health down -> apply chain MUST be skipped, no FreeRDP fallback.

        0.6.0 item B routed migrate's chain through
        ``core.provisioner.finish_provisioning`` with ``require_agent=True``.
        The hard agent gate now lives there (covered by
        test_finish_provisioning.py); at the migrate level we assert it is
        invoked with ``require_agent=True`` and that migrate reacts to a raised
        ``ProvisionAgentUnavailable`` with the skip guidance — never racing
        FreeRDP into install.bat's autologon session.
        """
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest
        from winpodx.core.pod import PodState
        from winpodx.core.provisioner import ProvisionAgentUnavailable

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.finish_provisioning") as mock_fp,
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)
            mock_fp.side_effect = ProvisionAgentUnavailable("agent /health did not answer")

            assert _apply_runtime_fixes_to_existing_guest(non_interactive=True) == 5

        out = capsys.readouterr().out
        assert mock_fp.call_args.kwargs.get("require_agent") is True, (
            "migrate must hard-gate on the agent (require_agent=True) so it never "
            "falls back to FreeRDP and kicks install.bat's autologon session"
        )
        assert "Agent not yet up" in out
        assert "kicking the autologon" in out

    def test_runs_apply_chain_when_agent_responds(self, tmp_path, monkeypatch, capsys):
        """Agent /health up -> finish_provisioning returns an all-ok results
        dict and migrate reports success (no skip guidance)."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest
        from winpodx.core.pod import PodState

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.finish_provisioning") as mock_fp,
            patch("winpodx.core.guest_sync.maybe_autosync", return_value=False),
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)
            mock_fp.return_value = {
                "wait_ready": "ok",
                "agent_settle": "ok",
                "apply_fixes": {
                    "max_sessions": "ok",
                    "rdp_timeouts": "ok",
                    "oem_runtime_fixes": "ok",
                    "vbs_launchers": "ok",
                    "multi_session": "ok",
                },
                "discovery": "skipped",
                "reverse_open": "skipped",
            }

            assert _apply_runtime_fixes_to_existing_guest(non_interactive=True) == 0

        out = capsys.readouterr().out
        mock_fp.assert_called_once()
        assert mock_fp.call_args.kwargs["respawn_agent"] is False
        assert "Agent not yet up" not in out
        assert "OK: applied" in out

    def test_reports_partial_runtime_apply_failure(self, tmp_path, monkeypatch, capsys):
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest
        from winpodx.core.pod import PodState

        with (
            patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.RUNNING)),
            patch(
                "winpodx.core.provisioner.finish_provisioning",
                return_value={
                    "wait_ready": "ok",
                    "apply_fixes": {"guest_share": "failed: agent health timed out"},
                    "discovery": "49 apps",
                },
            ),
            patch("winpodx.core.guest_sync.maybe_autosync", return_value=False),
        ):
            assert _apply_runtime_fixes_to_existing_guest(non_interactive=True) == 1

        assert "guest_share: failed: agent health timed out" in capsys.readouterr().out

    def test_skip_message_points_to_apply_fixes_for_recovery(self, tmp_path, monkeypatch, capsys):
        """Skip message must tell the user how to apply the chain manually
        once the agent is up — `winpodx pod apply-fixes` is the entry."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest
        from winpodx.core.pod import PodState
        from winpodx.core.provisioner import ProvisionAgentUnavailable

        with (
            patch("winpodx.core.pod.pod_status") as mock_status,
            patch("winpodx.core.provisioner.finish_provisioning") as mock_fp,
        ):
            mock_status.return_value = MagicMock(state=PodState.RUNNING)
            mock_fp.side_effect = ProvisionAgentUnavailable("timeout")

            _apply_runtime_fixes_to_existing_guest(non_interactive=True)

        out = capsys.readouterr().out
        assert "winpodx pod apply-fixes" in out


# --- discover_apps WINPODX_REQUIRE_AGENT gate (v0.4.0) ---


class TestDiscoverAppsRequireAgent:
    """v0.4.0 (post-rc1): WINPODX_REQUIRE_AGENT=1 (set by install.sh's
    post-install discovery) suppresses the FreeRDP-RemoteApp fallback
    inside discover_apps. Same rationale as the migrate gate: a fresh
    FreeRDP login while install.bat is in-flight kicks the autologon
    User session.
    """

    def test_raises_agent_unavailable_when_env_set_and_agent_down(self, tmp_path, monkeypatch):
        from winpodx.core.config import Config
        from winpodx.core.discovery import DiscoveryError, discover_apps

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        cfg = Config()
        cfg.pod.backend = "podman"
        cfg.save()

        monkeypatch.setenv("WINPODX_REQUIRE_AGENT", "1")

        # Avoid pod_status / runtime check failures by stubbing the
        # readiness probe + transport dispatch path.
        from winpodx.core.transport.base import HealthStatus

        with (
            patch("shutil.which", return_value="/usr/bin/podman"),
            patch(
                "winpodx.core.discovery._wait_for_transport_ready",
                lambda *a, **k: None,
            ),
            patch(
                "winpodx.core.discovery._ps_script_path",
                lambda: tmp_path / "discover_apps.ps1",
            ),
            patch("winpodx.core.transport.agent.AgentTransport.health") as mock_health,
        ):
            mock_health.return_value = HealthStatus(available=False, detail="connection refused")
            (tmp_path / "discover_apps.ps1").write_text("# stub\n", encoding="utf-8")

            try:
                discover_apps(cfg, timeout=5)
            except DiscoveryError as e:
                assert getattr(e, "kind", None) == "agent_unavailable"
                assert "WINPODX_REQUIRE_AGENT" in str(e) or "agent" in str(e).lower()
            else:
                raise AssertionError(
                    "discover_apps must raise DiscoveryError(kind='agent_unavailable') "
                    "when WINPODX_REQUIRE_AGENT=1 and agent /health is down"
                )

    def test_falls_back_to_freerdp_when_env_not_set(self, tmp_path, monkeypatch):
        """Default behavior (no env var) -> FreeRDP fallback still works.
        The gate is opt-in via env var; existing call sites keep their
        fallback semantics so GUI's Apply Fixes button etc. aren't
        affected."""
        from winpodx.core.config import Config
        from winpodx.core.discovery import discover_apps
        from winpodx.core.transport.base import HealthStatus
        from winpodx.core.windows_exec import WindowsExecResult

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        cfg = Config()
        cfg.pod.backend = "podman"
        cfg.save()

        monkeypatch.delenv("WINPODX_REQUIRE_AGENT", raising=False)

        # Stub script path + readiness probe; mock dispatch to return
        # an unavailable agent so the FreeRDP fallback path executes.
        with (
            patch("shutil.which", return_value="/usr/bin/podman"),
            patch(
                "winpodx.core.discovery._wait_for_transport_ready",
                lambda *a, **k: None,
            ),
            patch(
                "winpodx.core.discovery._ps_script_path",
                lambda: tmp_path / "discover_apps.ps1",
            ),
            patch("winpodx.core.transport.agent.AgentTransport.health") as mock_health,
            patch("winpodx.core.windows_exec.run_in_windows") as mock_run,
        ):
            mock_health.return_value = HealthStatus(available=False, detail="not up")
            mock_run.return_value = WindowsExecResult(rc=0, stdout="[]", stderr="")
            (tmp_path / "discover_apps.ps1").write_text("# stub\n", encoding="utf-8")

            apps = discover_apps(cfg, timeout=5)

        assert apps == []
        # discover_apps retries once on a suspiciously-empty result, so
        # 1-2 calls are both valid; the assertion that matters here is
        # that the FreeRDP fallback path executed at all (proving the
        # default behavior wasn't accidentally locked down).
        assert mock_run.call_count >= 1, (
            "without WINPODX_REQUIRE_AGENT, FreeRDP fallback path must execute"
        )


# --- _maybe_auto_migrate_storage (v0.4.x post-#122) ---


class TestMaybeAutoMigrateStorage:
    """Auto-migration on `winpodx migrate` for legacy named-volume btrfs users."""

    def _setup_cfg(self, tmp_path, monkeypatch, *, storage_path=""):
        # Redirect both XDG_CONFIG_HOME and HOME so the new defensive
        # guard's `default_target_path()` (= `~/.local/share/winpodx/
        # storage`) lands inside tmp_path. Without this, tests on a
        # developer machine with a real bind-mount migration would have
        # the guard return early and skip the migrate path entirely.
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))
        from winpodx.core.config import Config

        cfg = Config()
        cfg.pod.backend = "podman"
        cfg.pod.storage_path = storage_path
        cfg.save()
        return cfg

    def test_skips_when_default_target_already_populated(self, tmp_path, monkeypatch, capsys):
        """Defence against the kernalix7 2026-05-06 reproducer: if the
        default bind-mount target (``~/.local/share/winpodx/storage``) is
        already populated, REFUSE to auto-migrate even when
        ``cfg.pod.storage_path`` is empty. A populated target means a
        previous migration ran, so re-running would silently overwrite
        the user's already-NoCoW disk image with a fresh CoW-fragmented
        copy from the named volume."""
        self._setup_cfg(tmp_path, monkeypatch)  # storage_path = ""
        from winpodx.cli.migrate import _maybe_auto_migrate_storage

        # default_target_path() = ~/.local/share/winpodx/storage; HOME
        # was redirected to tmp_path, so we materialise a populated
        # target there.
        target = tmp_path / ".local" / "share" / "winpodx" / "storage"
        target.mkdir(parents=True)
        (target / "data.img").write_bytes(b"existing migration data")

        with (
            patch("winpodx.core.storage_migration.named_volume_exists") as mock_exists,
            patch("winpodx.core.storage_migration.execute_migration") as mock_exec,
        ):
            _maybe_auto_migrate_storage(non_interactive=True)

        # The defensive guard fires BEFORE the named_volume_exists check
        # (so we don't even touch the backend), and EXEC must not run.
        mock_exists.assert_not_called()
        mock_exec.assert_not_called()
        out = capsys.readouterr().out
        # User-facing skip notice with recovery instructions.
        assert "is not empty" in out
        assert 'storage_path = "' in out  # recipe to restore config

    def test_proceeds_when_default_target_empty_or_absent(self, tmp_path, monkeypatch):
        """Sanity: defensive guard does NOT misfire when the default
        target dir is empty or doesn't exist (the legitimate auto-
        migrate trigger condition)."""
        self._setup_cfg(tmp_path, monkeypatch)  # storage_path = ""
        from winpodx.cli.migrate import _maybe_auto_migrate_storage
        from winpodx.core.storage_migration import MigrationPlan, MigrationResult

        # Don't create the target; it must remain absent.
        src = tmp_path / "src"
        src.mkdir()

        plan = MigrationPlan(
            backend="podman",
            source_volume="winpodx-data",
            source_mountpoint=src,
            source_size_bytes=1024,
            target_path=tmp_path / ".local/share/winpodx/storage",
            target_fs="btrfs",
            chattr_will_run=True,
            free_bytes_target=10 << 30,
        )

        with (
            patch("winpodx.core.storage_migration.named_volume_exists", return_value=True),
            patch("winpodx.core.storage_migration.get_volume_mountpoint", return_value=src),
            patch("winpodx.utils.btrfs.detect_path_fs", return_value="btrfs"),
            patch("winpodx.core.storage_migration.plan_migration", return_value=plan),
            patch(
                "winpodx.core.storage_migration.execute_migration",
                return_value=MigrationResult(status="ok", detail="0 GiB to ..."),
            ) as mock_exec,
        ):
            _maybe_auto_migrate_storage(non_interactive=True)

        mock_exec.assert_called_once()

    def test_skips_when_storage_path_already_set(self, tmp_path, monkeypatch, capsys):
        # Use /tmp/winpodx-* — passes the new __post_init__ allowlist
        # (`/tmp` is allowed for test fixtures), so storage_path stays
        # set after Config.save round-trip.
        self._setup_cfg(tmp_path, monkeypatch, storage_path=str(tmp_path / "already-migrated"))
        from winpodx.cli.migrate import _maybe_auto_migrate_storage

        with (
            patch("winpodx.core.storage_migration.named_volume_exists") as mock_exists,
            patch("winpodx.core.storage_migration.execute_migration") as mock_exec,
        ):
            _maybe_auto_migrate_storage(non_interactive=True)

        mock_exists.assert_not_called()
        mock_exec.assert_not_called()

    def test_skips_when_no_named_volume(self, tmp_path, monkeypatch):
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _maybe_auto_migrate_storage

        with (
            patch("winpodx.core.storage_migration.named_volume_exists", return_value=False),
            patch("winpodx.core.storage_migration.execute_migration") as mock_exec,
        ):
            _maybe_auto_migrate_storage(non_interactive=True)

        mock_exec.assert_not_called()

    def test_skips_when_not_btrfs(self, tmp_path, monkeypatch):
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _maybe_auto_migrate_storage

        with (
            patch("winpodx.core.storage_migration.named_volume_exists", return_value=True),
            patch(
                "winpodx.core.storage_migration.get_volume_mountpoint",
                return_value=tmp_path / "src",
            ),
            patch("winpodx.utils.btrfs.detect_path_fs", return_value="ext4"),
            patch("winpodx.core.storage_migration.execute_migration") as mock_exec,
        ):
            _maybe_auto_migrate_storage(non_interactive=True)

        mock_exec.assert_not_called()

    def test_auto_executes_on_btrfs_non_interactive(self, tmp_path, monkeypatch, capsys):
        """install.sh path: btrfs + named volume → migrate without asking."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _maybe_auto_migrate_storage
        from winpodx.core.storage_migration import MigrationPlan, MigrationResult

        src = tmp_path / "src"
        src.mkdir()
        (src / "win.qcow2").write_bytes(b"x" * 1024)

        plan = MigrationPlan(
            backend="podman",
            source_volume="winpodx-data",
            source_mountpoint=src,
            source_size_bytes=1024,
            target_path=tmp_path / "target",
            target_fs="btrfs",
            chattr_will_run=True,
            free_bytes_target=10 << 30,
        )

        with (
            patch("winpodx.core.storage_migration.named_volume_exists", return_value=True),
            patch("winpodx.core.storage_migration.get_volume_mountpoint", return_value=src),
            patch("winpodx.utils.btrfs.detect_path_fs", return_value="btrfs"),
            patch("winpodx.core.storage_migration.plan_migration", return_value=plan),
            patch(
                "winpodx.core.storage_migration.execute_migration",
                return_value=MigrationResult(status="ok", detail="0 GiB to ..."),
            ) as mock_exec,
        ):
            _maybe_auto_migrate_storage(non_interactive=True)

        mock_exec.assert_called_once()
        out = capsys.readouterr().out
        assert "non-interactive" in out
        assert "OK:" in out

    def test_interactive_prompts_before_migrating(self, tmp_path, monkeypatch, capsys):
        """interactive run: prompt user, skip if they say no."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _maybe_auto_migrate_storage
        from winpodx.core.storage_migration import MigrationPlan

        src = tmp_path / "src"
        src.mkdir()

        plan = MigrationPlan(
            backend="podman",
            source_volume="winpodx-data",
            source_mountpoint=src,
            source_size_bytes=0,
            target_path=tmp_path / "target",
            target_fs="btrfs",
            chattr_will_run=True,
            free_bytes_target=10 << 30,
        )

        with (
            patch("winpodx.core.storage_migration.named_volume_exists", return_value=True),
            patch("winpodx.core.storage_migration.get_volume_mountpoint", return_value=src),
            patch("winpodx.utils.btrfs.detect_path_fs", return_value="btrfs"),
            patch("winpodx.core.storage_migration.plan_migration", return_value=plan),
            patch("winpodx.core.storage_migration.execute_migration") as mock_exec,
            patch("winpodx.cli.migrate._prompt_yes", return_value=False),
        ):
            _maybe_auto_migrate_storage(non_interactive=False)

        mock_exec.assert_not_called()
        out = capsys.readouterr().out
        assert "Skipped" in out

    def test_failed_migration_preserves_named_volume(self, tmp_path, monkeypatch, capsys):
        """If execute_migration returns failed, surface retry hint and don't crash."""
        self._setup_cfg(tmp_path, monkeypatch)
        from winpodx.cli.migrate import _maybe_auto_migrate_storage
        from winpodx.core.storage_migration import MigrationPlan, MigrationResult

        src = tmp_path / "src"
        src.mkdir()

        plan = MigrationPlan(
            backend="podman",
            source_volume="winpodx-data",
            source_mountpoint=src,
            source_size_bytes=0,
            target_path=tmp_path / "target",
            target_fs="btrfs",
            chattr_will_run=True,
            free_bytes_target=10 << 30,
        )

        with (
            patch("winpodx.core.storage_migration.named_volume_exists", return_value=True),
            patch("winpodx.core.storage_migration.get_volume_mountpoint", return_value=src),
            patch("winpodx.utils.btrfs.detect_path_fs", return_value="btrfs"),
            patch("winpodx.core.storage_migration.plan_migration", return_value=plan),
            patch(
                "winpodx.core.storage_migration.execute_migration",
                return_value=MigrationResult(status="failed", detail="rsync interrupted"),
            ),
        ):
            _maybe_auto_migrate_storage(non_interactive=True)

        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "rsync interrupted" in out
        assert "winpodx setup --migrate-storage" in out


# --- _refresh_compose_for_upgrade: recreate on compose change ---


def _compose_cfg():
    from winpodx.core.config import DOCKUR_IMAGE_PIN

    cfg = MagicMock()
    cfg.pod.backend = "podman"
    cfg.pod.image = DOCKUR_IMAGE_PIN  # already pinned → isolate the compose-diff path
    return cfg


def test_compose_refresh_recreates_when_content_changed(tmp_path):
    from winpodx.cli.migrate import _refresh_compose_for_upgrade
    from winpodx.core.pod import PodState

    compose = tmp_path / "compose.yaml"
    compose.write_text("OLD", encoding="utf-8")
    with (
        patch("winpodx.core.config.Config.load", return_value=_compose_cfg()),
        patch("winpodx.utils.paths.config_dir", return_value=tmp_path),
        patch(
            "winpodx.core.compose.generate_compose",
            side_effect=lambda c: compose.write_text("NEW", encoding="utf-8"),
        ),
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.RUNNING)),
        patch("winpodx.core.pod.stop_pod") as stop,
        patch("winpodx.core.pod.start_pod") as start,
    ):
        _refresh_compose_for_upgrade()
    stop.assert_called_once()
    start.assert_called_once()


def test_compose_refresh_skips_recreate_when_content_unchanged(tmp_path):
    from winpodx.cli.migrate import _refresh_compose_for_upgrade
    from winpodx.core.pod import PodState

    compose = tmp_path / "compose.yaml"
    compose.write_text("SAME", encoding="utf-8")
    with (
        patch("winpodx.core.config.Config.load", return_value=_compose_cfg()),
        patch("winpodx.utils.paths.config_dir", return_value=tmp_path),
        patch(
            "winpodx.core.compose.generate_compose",
            side_effect=lambda c: compose.write_text("SAME", encoding="utf-8"),
        ),
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.RUNNING)),
        patch("winpodx.core.pod.stop_pod") as stop,
        patch("winpodx.core.pod.start_pod") as start,
    ):
        _refresh_compose_for_upgrade()
    stop.assert_not_called()
    start.assert_not_called()


def test_compose_refresh_preserves_existing_arm_image(tmp_path):
    from winpodx.cli.migrate import _refresh_compose_for_upgrade

    compose = tmp_path / "compose.yaml"
    compose.write_text("SAME", encoding="utf-8")
    cfg = MagicMock()
    cfg.pod.backend = "podman"
    existing_image = "docker.io/dockurr/windows-arm@sha256:existing"
    cfg.pod.image = existing_image

    with (
        patch("winpodx.core.config.Config.load", return_value=cfg),
        patch("platform.machine", return_value="aarch64"),
        patch("winpodx.utils.paths.config_dir", return_value=tmp_path),
        patch(
            "winpodx.core.compose.generate_compose",
            side_effect=lambda c: compose.write_text("SAME", encoding="utf-8"),
        ),
    ):
        _refresh_compose_for_upgrade()

    assert cfg.pod.image == existing_image
    cfg.save.assert_not_called()


def test_compose_refresh_preserves_custom_x86_image(tmp_path):
    from winpodx.cli.migrate import _refresh_compose_for_upgrade

    compose = tmp_path / "compose.yaml"
    compose.write_text("SAME", encoding="utf-8")
    cfg = MagicMock()
    cfg.pod.backend = "podman"
    existing_image = "registry.example/windows@sha256:custom"
    cfg.pod.image = existing_image

    with (
        patch("winpodx.core.config.Config.load", return_value=cfg),
        patch("platform.machine", return_value="x86_64"),
        patch("winpodx.utils.paths.config_dir", return_value=tmp_path),
        patch(
            "winpodx.core.compose.generate_compose",
            side_effect=lambda c: compose.write_text("SAME", encoding="utf-8"),
        ),
    ):
        _refresh_compose_for_upgrade()

    assert cfg.pod.image == existing_image
    cfg.save.assert_not_called()


def test_whats_new_selects_and_orders_every_release_in_range(monkeypatch, capsys):
    monkeypatch.setattr(
        "winpodx.cli.migrate._VERSION_NOTES",
        {"0.3.0": ["third"], "0.1.9": ["first"], "0.2.0": ["second"]},
    )

    _print_whats_new("0.1.8", "0.3.0")

    out = capsys.readouterr().out
    assert out.index("0.1.9") < out.index("0.2.0") < out.index("0.3.0")
    assert all(note in out for note in ("first", "second", "third"))


def test_cleanup_legacy_entries_removes_desktops_and_matching_icons(tmp_path, monkeypatch, capsys):
    from winpodx.cli.migrate import _maybe_cleanup_legacy_bundled

    apps = tmp_path / "applications"
    icons = tmp_path / "icons"
    apps.mkdir()
    stale = apps / "winpodx-excel-o365.desktop"
    stale.write_text("legacy", encoding="utf-8")
    for relative in (
        "scalable/apps/winpodx-excel-o365.svg",
        "32x32/apps/winpodx-excel-o365.png",
    ):
        icon = icons / relative
        icon.parent.mkdir(parents=True, exist_ok=True)
        icon.write_text("icon", encoding="utf-8")
    monkeypatch.setattr("winpodx.utils.paths.applications_dir", lambda: apps)
    monkeypatch.setattr("winpodx.utils.paths.icons_dir", lambda: icons)
    monkeypatch.setattr("winpodx.cli.migrate._prompt_yes", lambda *_a, **_k: True)

    _maybe_cleanup_legacy_bundled(non_interactive=False)

    assert not stale.exists()
    assert not (icons / "scalable/apps/winpodx-excel-o365.svg").exists()
    assert not (icons / "32x32/apps/winpodx-excel-o365.png").exists()
    assert "Removed 1 of 1" in capsys.readouterr().out


def test_cleanup_legacy_entries_noninteractive_lists_without_deleting(
    tmp_path, monkeypatch, capsys
):
    from winpodx.cli.migrate import _maybe_cleanup_legacy_bundled

    apps = tmp_path / "applications"
    apps.mkdir()
    stale = apps / "winpodx-notepad.desktop"
    stale.write_text("legacy", encoding="utf-8")
    monkeypatch.setattr("winpodx.utils.paths.applications_dir", lambda: apps)

    _maybe_cleanup_legacy_bundled(non_interactive=True)

    assert stale.exists()
    out = capsys.readouterr().out
    assert "winpodx-notepad.desktop" in out
    assert "skipping cleanup" in out


@pytest.mark.parametrize(
    ("runtime_status", "refresh_status", "expected"), [(0, 0, 0), (4, 5, 4), (5, 4, 4), (5, 0, 5)]
)
def test_run_migrate_interactive_crossing_legacy_boundary_runs_cleanup_and_refresh(
    tmp_path, monkeypatch, runtime_status, refresh_status, expected
):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.cli.migrate.__version__", "0.1.9")
    (tmp_path / "installed_version.txt").write_text("0.1.8\n", encoding="utf-8")
    _stub_guest_apply(monkeypatch)
    cleanup = MagicMock()
    refresh = MagicMock(return_value=refresh_status)
    monkeypatch.setattr(
        "winpodx.cli.migrate._apply_runtime_fixes_to_existing_guest",
        lambda *args, **kwargs: runtime_status,
    )
    monkeypatch.setattr("winpodx.cli.migrate._maybe_cleanup_legacy_bundled", cleanup)
    monkeypatch.setattr("winpodx.cli.migrate._attempt_refresh", refresh)
    monkeypatch.setattr("winpodx.cli.migrate._prompt_yes", lambda *_a, **_k: True)

    assert run_migrate(_args(no_refresh=False, non_interactive=False)) == expected

    cleanup.assert_called_once_with(False)
    refresh.assert_called_once_with()
    assert (tmp_path / "installed_version.txt").read_text().strip() == "0.1.9"


def test_run_migrate_current_empty_menu_queues_discovery(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.utils.pending.config_dir", lambda: tmp_path)
    monkeypatch.setattr("winpodx.cli.migrate._apps_registered", lambda: False)
    _stub_guest_apply(monkeypatch)
    from winpodx import __version__ as current

    (tmp_path / "installed_version.txt").write_text(current + "\n", encoding="utf-8")

    assert run_migrate(_args(no_refresh=False, non_interactive=True)) == 0

    from winpodx.utils import pending

    assert "discovery" in pending.list_pending()
    assert "App menu is empty" in capsys.readouterr().out


def test_probe_password_sync_success_uses_agent_transport(tmp_path, monkeypatch, capsys):
    TestProbePasswordSync()._setup_cfg(tmp_path, monkeypatch)
    from winpodx.cli.migrate import _probe_password_sync
    from winpodx.core.pod import PodState

    transport = MagicMock(name="agent")
    transport.name = "agent"
    with (
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.RUNNING)),
        patch("winpodx.core.provisioner.wait_for_windows_responsive", return_value=True),
        patch("winpodx.core.transport.dispatch", return_value=transport),
        patch("winpodx.core.windows_exec.run_in_windows") as fallback,
    ):
        _probe_password_sync(non_interactive=True)

    transport.exec.assert_called_once_with(
        "Write-Output 'sync-check'", timeout=60, description="probe-password-sync"
    )
    fallback.assert_not_called()
    assert "Probing Windows-side authentication" in capsys.readouterr().out


def test_probe_password_sync_dispatch_failure_falls_back_to_windows_exec(
    tmp_path, monkeypatch, capsys
):
    TestProbePasswordSync()._setup_cfg(tmp_path, monkeypatch)
    from winpodx.cli.migrate import _probe_password_sync
    from winpodx.core.pod import PodState

    with (
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.RUNNING)),
        patch("winpodx.core.provisioner.wait_for_windows_responsive", return_value=True),
        patch("winpodx.core.transport.dispatch", side_effect=RuntimeError("agent down")),
        patch("winpodx.core.windows_exec.run_in_windows") as fallback,
    ):
        _probe_password_sync(non_interactive=True)

    fallback.assert_called_once()
    assert fallback.call_args.kwargs == {"description": "probe-password-sync", "timeout": 60}
    assert "Probing Windows-side authentication" in capsys.readouterr().out


def test_storage_migration_reports_plan_error(tmp_path, monkeypatch, capsys):
    TestMaybeAutoMigrateStorage()._setup_cfg(tmp_path, monkeypatch)
    from winpodx.cli.migrate import _maybe_auto_migrate_storage

    source = tmp_path / "source"
    with (
        patch("winpodx.core.storage_migration.named_volume_exists", return_value=True),
        patch("winpodx.core.storage_migration.get_volume_mountpoint", return_value=source),
        patch("winpodx.utils.btrfs.detect_path_fs", return_value="btrfs"),
        patch("winpodx.core.storage_migration.plan_migration", return_value="not enough space"),
        patch("winpodx.core.storage_migration.execute_migration") as execute,
    ):
        _maybe_auto_migrate_storage(non_interactive=True)

    execute.assert_not_called()
    out = capsys.readouterr().out
    assert "not enough space" in out
    assert "Manual retry" in out


def test_runtime_apply_stopped_interactive_decline_does_not_start(tmp_path, monkeypatch, capsys):
    TestApplyRuntimeFixesAgentGate()._setup_cfg(tmp_path, monkeypatch)
    from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest
    from winpodx.core.pod import PodState

    with (
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.STOPPED)),
        patch("winpodx.cli.migrate._prompt_yes", return_value=False),
        patch("winpodx.core.provisioner.ensure_ready") as ensure,
    ):
        assert _apply_runtime_fixes_to_existing_guest(non_interactive=False) == 0

    ensure.assert_not_called()
    assert "Skipped" in capsys.readouterr().out
    assert not (tmp_path / "winpodx" / ".pending_setup").exists()


def test_runtime_apply_missing_helpers_is_not_a_readiness_failure(monkeypatch, capsys):
    import sys

    from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest

    monkeypatch.setitem(sys.modules, "winpodx.core.provisioner", None)
    assert _apply_runtime_fixes_to_existing_guest(non_interactive=True) == 1
    assert "cannot load provisioner helpers" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("failure", "expected"), [("rdp", 4), ("image", 4), ("permission", 1), ("import", 1)]
)
@pytest.mark.parametrize("refresh", [False, True])
def test_stopped_guest_setup_distinguishes_readiness_from_host_errors(
    tmp_path, monkeypatch, capsys, failure, expected, refresh
):
    from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest, _attempt_refresh
    from winpodx.core.pod import PodState
    from winpodx.core.pod.disguise import DisguiseImageError
    from winpodx.core.provisioner import ProvisionError

    TestApplyRuntimeFixesAgentGate()._setup_cfg(tmp_path, monkeypatch)
    error_type = {
        "rdp": ProvisionError,
        "image": DisguiseImageError,
        "permission": PermissionError,
        "import": ImportError,
    }[failure]
    with (
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.STOPPED)),
        patch("winpodx.cli.migrate._pod_is_running", return_value=False),
        patch("winpodx.cli.migrate._prompt_yes", return_value=True),
        patch("winpodx.core.provisioner.ensure_ready", side_effect=error_type("example error")),
    ):
        status = _attempt_refresh() if refresh else _apply_runtime_fixes_to_existing_guest(True)

    assert status == expected
    out = capsys.readouterr().out
    assert "example error" in out
    assert ("winpodx pod start --wait" in out) == (expected == 4)


def test_runtime_apply_stopped_noninteractive_starts_and_applies(tmp_path, monkeypatch, capsys):
    TestApplyRuntimeFixesAgentGate()._setup_cfg(tmp_path, monkeypatch)
    from winpodx.cli.migrate import _apply_runtime_fixes_to_existing_guest
    from winpodx.core.pod import PodState

    with (
        patch("winpodx.core.pod.pod_status", return_value=MagicMock(state=PodState.STOPPED)),
        patch("winpodx.core.provisioner.ensure_ready") as ensure,
        patch(
            "winpodx.core.provisioner.finish_provisioning",
            return_value={"wait_ready": "ok"},
        ) as provision,
        patch("winpodx.core.guest_sync.maybe_autosync", return_value=False),
    ):
        assert _apply_runtime_fixes_to_existing_guest(non_interactive=True) == 0

    ensure.assert_called_once()
    provision.assert_called_once()
    assert "OK: applied to existing guest" in capsys.readouterr().out


def test_attempt_refresh_running_guest_persists_discovered_apps(monkeypatch, capsys):
    from winpodx.cli.migrate import _attempt_refresh

    cfg = MagicMock()
    apps = [MagicMock(), MagicMock()]
    with (
        patch("winpodx.core.config.Config.load", return_value=cfg),
        patch("winpodx.cli.migrate._pod_is_running", return_value=True),
        patch("winpodx.core.provisioner.wait_for_windows_responsive", return_value=True),
        patch("winpodx.core.discovery.discover_apps", return_value=apps),
        patch("winpodx.core.discovery.persist_discovered", return_value=["a", "b"]) as persist,
    ):
        _attempt_refresh()

    persist.assert_called_once_with(apps)
    assert "Discovered 2 app(s); wrote 2 profile(s)" in capsys.readouterr().out


def test_attempt_refresh_declines_to_start_stopped_pod(monkeypatch, capsys):
    from winpodx.cli.migrate import _attempt_refresh

    with (
        patch("winpodx.core.config.Config.load", return_value=MagicMock()),
        patch("winpodx.cli.migrate._pod_is_running", return_value=False),
        patch("winpodx.cli.migrate._prompt_yes", return_value=False),
        patch("winpodx.core.discovery.discover_apps") as discover,
    ):
        _attempt_refresh()

    discover.assert_not_called()
    assert "Skipping refresh" in capsys.readouterr().out


def test_pod_is_running_uses_selected_runtime_and_container(monkeypatch):
    from winpodx.cli.migrate import _pod_is_running

    cfg = SimpleNamespace(pod=SimpleNamespace(backend="docker", container_name="custom"))
    run = MagicMock(return_value=SimpleNamespace(stdout="Running\n"))
    monkeypatch.setattr("winpodx.cli.migrate.subprocess.run", run)

    assert _pod_is_running(cfg) is True
    assert run.call_args.args[0][:4] == ["docker", "ps", "--filter", "name=custom"]


# --- HostVersionStatus / get_host_version_status (read-only host marker API) ---


def _marker(tmp_path, raw: bytes):
    (tmp_path / "installed_version.txt").write_bytes(raw)


def test_host_version_status_is_frozen_slotted_dataclass():
    status = HostVersionStatus(state="current", installed_version="0.11.0")
    assert status.state == "current"
    assert status.installed_version == "0.11.0"
    assert not hasattr(status, "__dict__")  # slots=True
    with pytest.raises(FrozenInstanceError):
        setattr(status, "state", "outdated")


def test_host_version_status_missing_marker_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    status = get_host_version_status("0.11.0")
    assert status == HostVersionStatus(state="unknown", installed_version=None)
    # Read-only: no marker was created.
    assert not (tmp_path / "installed_version.txt").exists()


def test_host_version_status_empty_marker_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"\n")
    assert get_host_version_status("0.11.0").state == "unknown"


def test_host_version_status_oversized_marker_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.11.0" + b"X" * 1024)
    assert get_host_version_status("0.11.0").state == "unknown"


def test_host_version_status_binary_marker_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"\xff\xfe\x00\x01bad")
    assert get_host_version_status("0.11.0").state == "unknown"


def test_host_version_status_unreadable_marker_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    # A directory at the marker path makes open() raise OSError.
    (tmp_path / "installed_version.txt").mkdir()
    assert get_host_version_status("0.11.0").state == "unknown"


def test_host_version_status_malformed_with_config_exists_unknown(tmp_path, monkeypatch):
    """No pre-tracker baseline: config existing must NOT yield 'current'."""
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    (tmp_path / "winpodx.toml").write_text("[rdp]\nuser = 'x'\n", encoding="utf-8")
    _marker(tmp_path, b"not-a-version\n")
    status = get_host_version_status("0.11.0")
    assert status.state == "unknown"
    assert status.installed_version is None


def test_host_version_status_invalid_marker_is_quiet(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.11.0; rm -rf /\n")
    get_host_version_status("0.11.0")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_host_version_status_equal_current(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.11.0\n")
    assert get_host_version_status("0.11.0") == HostVersionStatus(
        state="current", installed_version="0.11.0"
    )


def test_host_version_status_fourth_segment_outdated(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.11.0\n")
    status = get_host_version_status("0.11.0.1")
    assert status.state == "outdated"
    assert status.installed_version == "0.11.0"


def test_host_version_status_fourth_segment_newer_current(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.11.0.1\n")
    status = get_host_version_status("0.11.0")
    assert status.state == "current"
    assert status.installed_version == "0.11.0.1"


def test_host_version_status_patch_outdated(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.11.0\n")
    assert get_host_version_status("0.11.1").state == "outdated"


def test_host_version_status_suffix_equality_current(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.1.8rc1\n")
    status = get_host_version_status("0.1.8")
    assert status.state == "current"
    assert status.installed_version == "0.1.8rc1"


def test_host_version_status_marker_bytes_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    raw = b"0.11.0\n"
    _marker(tmp_path, raw)
    get_host_version_status("0.11.0.1")
    assert (tmp_path / "installed_version.txt").read_bytes() == raw


def test_host_version_status_does_not_invoke_migration(tmp_path, monkeypatch):
    monkeypatch.setattr("winpodx.cli.migrate.config_dir", lambda: tmp_path)
    _marker(tmp_path, b"0.11.0\n")
    with patch("winpodx.cli.migrate.run_migrate") as migrate_mock:
        get_host_version_status("0.11.0.1")
    migrate_mock.assert_not_called()
