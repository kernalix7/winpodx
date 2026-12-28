# SPDX-License-Identifier: MIT
"""Unit tests for guest-sync host-side logic.

The guest-mutating steps (OEM delivery, urlacl, agent restart over /exec)
are covered by the real-Windows smoke gate, not here. These tests pin the
version-stamp comparison, the parse, and the trigger gating."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from winpodx.core.config import Config
from winpodx.core.guest_sync import (
    GuestVersion,
    guest_sync_needed,
    host_version,
    maybe_autosync,
)


def test_host_version_shape() -> None:
    hv = host_version()
    assert isinstance(hv, GuestVersion)
    assert hv.winpodx  # non-empty
    assert hv.oem_bundle  # non-empty


def test_guest_version_equality() -> None:
    a = GuestVersion(winpodx="0.5.8", oem_bundle="25")
    assert a == GuestVersion(winpodx="0.5.8", oem_bundle="25")
    assert a != GuestVersion(winpodx="0.5.9", oem_bundle="25")
    assert a != GuestVersion(winpodx="0.5.8", oem_bundle="26")


def _cfg() -> Config:
    cfg = Config()
    cfg.pod.backend = "podman"
    cfg.pod.guest_autosync = True
    return cfg


def test_guest_sync_needed_when_stamp_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("winpodx.core.guest_sync.read_guest_version", lambda cfg: None)
    assert guest_sync_needed(_cfg()) is True


def test_guest_sync_needed_when_older(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "winpodx.core.guest_sync.read_guest_version",
        lambda cfg: GuestVersion(winpodx="0.0.1", oem_bundle="1"),
    )
    assert guest_sync_needed(_cfg()) is True


def test_guest_sync_not_needed_when_current(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("winpodx.core.guest_sync.read_guest_version", lambda cfg: host_version())
    assert guest_sync_needed(_cfg()) is False


def _agent_up(monkeypatch: pytest.MonkeyPatch, *, up: bool = True) -> None:
    """Patch AgentClient so maybe_autosync's health gate passes (or fails)."""
    import winpodx.core.agent as agent_mod

    class _Client:
        def __init__(self, cfg):  # noqa: ANN001
            pass

        def health(self):
            if not up:
                raise agent_mod.AgentUnavailableError("down")
            return {"ok": True, "started_at": "old"}

    monkeypatch.setattr(agent_mod, "AgentClient", _Client)


def test_maybe_autosync_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg()
    cfg.pod.guest_autosync = False
    monkeypatch.setattr(
        "winpodx.core.guest_sync.sync_guest",
        lambda *a, **k: pytest.fail("sync should not run when disabled"),
    )
    assert maybe_autosync(cfg) is False


def test_maybe_autosync_skips_when_current(monkeypatch: pytest.MonkeyPatch) -> None:
    _agent_up(monkeypatch)
    monkeypatch.setattr("winpodx.core.guest_sync.read_guest_version", lambda cfg: host_version())
    monkeypatch.setattr(
        "winpodx.core.guest_sync.sync_guest",
        lambda *a, **k: pytest.fail("sync should not run when current"),
    )
    assert maybe_autosync(_cfg()) is False


def test_maybe_autosync_runs_when_stamp_older(monkeypatch: pytest.MonkeyPatch) -> None:
    _agent_up(monkeypatch)
    monkeypatch.setattr(
        "winpodx.core.guest_sync.read_guest_version",
        lambda cfg: GuestVersion(winpodx="0.0.1", oem_bundle="1"),
    )
    sync = MagicMock(return_value={"agent_back": "ok", "stamp": "ok"})
    monkeypatch.setattr("winpodx.core.guest_sync.sync_guest", sync)
    assert maybe_autosync(_cfg()) is True
    sync.assert_called_once()


def test_maybe_autosync_runs_for_existing_v0121_guest(monkeypatch: pytest.MonkeyPatch) -> None:
    _agent_up(monkeypatch)
    stamp = GuestVersion(winpodx="0.12.1", oem_bundle="32")
    monkeypatch.setattr("winpodx.core.guest_sync.read_guest_version", lambda cfg: stamp)
    sync = MagicMock(return_value={"agent_back": "ok", "stamp": "ok"})
    monkeypatch.setattr("winpodx.core.guest_sync.sync_guest", sync)

    cfg = _cfg()
    assert maybe_autosync(cfg)
    sync.assert_called_once_with(cfg)


def test_maybe_autosync_propagates_restart_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    _agent_up(monkeypatch)
    monkeypatch.setattr(guest_sync, "read_guest_version", lambda cfg: GuestVersion("old", "old"))
    monkeypatch.setattr(guest_sync, "host_version", lambda: GuestVersion("new", "new"))
    monkeypatch.setattr(
        guest_sync,
        "sync_guest",
        lambda cfg: {"agent_restart": "ok", "agent_back": "failed: agent did not return"},
    )
    with pytest.raises(guest_sync.GuestSyncError, match="agent_back: failed"):
        maybe_autosync(_cfg())


def test_maybe_autosync_absent_stamp_records_no_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    _agent_up(monkeypatch)
    # Fresh install / pre-stamp pod: must NOT sync (would disrupt first-boot
    # agent bring-up) -- just record the version.
    monkeypatch.setattr("winpodx.core.guest_sync.read_guest_version", lambda cfg: None)
    wrote = {"n": 0}
    monkeypatch.setattr(
        "winpodx.core.guest_sync.write_guest_version",
        lambda *a, **k: wrote.__setitem__("n", wrote["n"] + 1) or True,
    )
    monkeypatch.setattr(
        "winpodx.core.guest_sync.sync_guest",
        lambda *a, **k: pytest.fail("sync must not run when stamp absent (fresh install)"),
    )
    assert maybe_autosync(_cfg()) is False
    assert wrote["n"] == 1


def test_maybe_autosync_skips_unsupported_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _cfg()
    cfg.pod.backend = "manual"
    monkeypatch.setattr(
        "winpodx.core.guest_sync.sync_guest",
        lambda *a, **k: pytest.fail("sync should not run on the manual backend"),
    )
    assert maybe_autosync(cfg) is False


def test_read_guest_version_parses_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    class _R:
        ok = True
        stdout = json.dumps({"winpodx": "0.5.8", "oem_bundle": "25"})
        stderr = ""
        rc = 0

    # read_guest_version goes through the agent-first run_via_transport
    # (imported inside the function); patch it on the source module.
    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", lambda *a, **k: _R())
    gv = guest_sync.read_guest_version(_cfg())
    assert gv == GuestVersion(winpodx="0.5.8", oem_bundle="25")


def test_write_guest_version_uses_agent_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    # The stamp write must go through the windowless agent transport, not the
    # FreeRDP run_in_windows path (which flashed a window + hit a 30s
    # RemoteApp-activation timeout on a fresh first boot). #341-followup.
    from winpodx.core import guest_sync

    class _R:
        ok = True
        stdout = ""
        stderr = ""
        rc = 0

    calls: list[str] = []

    def _fake_transport(cfg, payload, *, timeout=60, description="winpodx-exec"):
        calls.append(description)
        return _R()

    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", _fake_transport)
    # If anything reaches the FreeRDP path the test fails loudly.
    monkeypatch.setattr(
        "winpodx.core.windows_exec.run_in_windows",
        lambda *a, **k: pytest.fail("stamp write must not use FreeRDP run_in_windows"),
    )
    assert guest_sync.write_guest_version(_cfg(), GuestVersion("0.5.9", "26")) is True
    assert calls == ["guest-version-write"]


def test_write_guest_version_defers_on_exec_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # A transitioning agent fails clean -> False (best-effort, retried next
    # start); no exception escapes to the install flow.
    from winpodx.core import guest_sync
    from winpodx.core.windows_exec import WindowsExecError

    def _boom(*a, **k):
        raise WindowsExecError("agent transitioning")

    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", _boom)
    assert guest_sync.write_guest_version(_cfg(), GuestVersion("0.5.9", "26")) is False


def test_config_guest_autosync_default_and_coerce() -> None:
    cfg = Config()
    assert cfg.pod.guest_autosync is True
    cfg.pod.guest_autosync = "nope"  # type: ignore[assignment]
    cfg.pod.__post_init__()
    assert cfg.pod.guest_autosync is True


def test_maybe_autosync_skips_when_agent_down(monkeypatch: pytest.MonkeyPatch) -> None:
    # Agent not up (fresh install bringing it online): skip silently --
    # no read/write/sync, no FreeRDP fallback (#install-cleanliness).
    _agent_up(monkeypatch, up=False)
    monkeypatch.setattr(
        "winpodx.core.guest_sync.read_guest_version",
        lambda cfg: pytest.fail("must not touch guest when agent down"),
    )
    monkeypatch.setattr(
        "winpodx.core.guest_sync.sync_guest",
        lambda *a, **k: pytest.fail("must not sync when agent down"),
    )
    assert maybe_autosync(_cfg()) is False


@pytest.mark.parametrize("restart_verified", [True, False])
def test_sync_guest_uses_windowless_transport_not_freerdp(
    monkeypatch: pytest.MonkeyPatch, restart_verified: bool
) -> None:
    # All guest-mutating steps must ride the windowless agent channel; touching
    # FreeRDP run_in_windows pops a visible console (the flash regression that
    # appeared once guest-sync first fired on a 0.5.8 -> 0.5.9 upgrade).
    from winpodx.core import guest_sync, provisioner

    class _R:
        ok = True
        rc = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", lambda *a, **k: _R())
    monkeypatch.setattr(
        "winpodx.core.windows_exec.run_in_windows",
        lambda *a, **k: pytest.fail("sync_guest must not use FreeRDP run_in_windows (flash)"),
    )
    monkeypatch.setattr(guest_sync, "_serve_oem", lambda cfg: None)
    monkeypatch.setattr(guest_sync, "_stop_oem_server", lambda cfg: None)
    lifecycle = MagicMock()
    lifecycle.wait_back.return_value = restart_verified
    lifecycle.stamp.return_value = True
    monkeypatch.setattr(guest_sync, "_write_stamp_with_retry", lifecycle.stamp)
    monkeypatch.setattr(guest_sync, "_wait_agent_back", lifecycle.wait_back)
    apply_fixes = MagicMock(return_value={"example": "ok"})
    monkeypatch.setattr(provisioner, "apply_windows_runtime_fixes", apply_fixes)

    monkeypatch.setattr(guest_sync, "uuid4", lambda: SimpleNamespace(hex="restart-id"))
    results = guest_sync.sync_guest(_cfg(), force=True)
    apply_fixes.assert_called_once_with(_cfg(), respawn_agent=False)
    assert results.get("oem_delivery") == "ok"
    assert results.get("agent_restart") == "ok"
    lifecycle.wait_back.assert_called_once_with(_cfg(), restart_id="restart-id")
    if restart_verified:
        assert results["agent_back"] == results["stamp"] == "ok"
        assert [call[0] for call in lifecycle.mock_calls] == ["wait_back", "stamp"]
    else:
        assert results["agent_back"].startswith("failed")
        assert results["stamp"].startswith("skipped")
        lifecycle.stamp.assert_not_called()


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (MagicMock(ok=False, stdout="ignored"), None),
        (MagicMock(ok=True, stdout="  "), None),
        (MagicMock(ok=True, stdout="not-json"), None),
    ],
)
def test_read_guest_version_rejects_failed_or_hostile_output(
    monkeypatch: pytest.MonkeyPatch, result, expected
) -> None:
    from winpodx.core import guest_sync

    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", lambda *a, **k: result)
    assert guest_sync.read_guest_version(_cfg()) is expected


def test_read_guest_version_handles_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync
    from winpodx.core.windows_exec import WindowsExecError

    def fail(*_args, **_kwargs):
        raise WindowsExecError("offline")

    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", fail)
    assert guest_sync.read_guest_version(_cfg()) is None


def test_backend_exec_validates_backend_before_running(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    cfg = _cfg()
    cfg.pod.backend = "manual"
    run = MagicMock()
    monkeypatch.setattr(guest_sync.subprocess, "run", run)
    with pytest.raises(guest_sync.GuestSyncError, match="not available"):
        guest_sync._backend_exec(cfg, ["ps"])
    run.assert_not_called()


def test_backend_exec_uses_specific_backend_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    monkeypatch.setattr(guest_sync.shutil, "which", lambda name: f"/usr/bin/{name}")
    run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr(guest_sync.subprocess, "run", run)
    result = guest_sync._backend_exec(_cfg(), ["exec", "winpodx", "true"], timeout=7)
    assert result.returncode == 0
    run.assert_called_once_with(
        ["podman", "exec", "winpodx", "true"],
        capture_output=True,
        text=True,
        timeout=7,
        env=None,
    )


def test_serve_oem_rejects_missing_install_script(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    monkeypatch.setattr(
        guest_sync, "_backend_exec", lambda *a, **k: MagicMock(returncode=1, stderr="missing")
    )
    with pytest.raises(guest_sync.GuestSyncError, match="install.bat missing"):
        guest_sync._serve_oem(_cfg())


def test_serve_oem_rejects_failed_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    responses = iter(
        [MagicMock(returncode=0, stderr=""), MagicMock(returncode=2, stderr="tar denied")]
    )
    monkeypatch.setattr(guest_sync, "_backend_exec", lambda *a, **k: next(responses))
    with pytest.raises(guest_sync.GuestSyncError, match="tar /oem failed: tar denied"):
        guest_sync._serve_oem(_cfg())


def test_serve_oem_stages_and_serves_without_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    calls = []

    def fake_exec(_cfg, args, *, timeout=60):
        calls.append((args, timeout))
        return MagicMock(returncode=0, stderr="")

    monkeypatch.setattr(guest_sync, "_backend_exec", fake_exec)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    guest_sync._serve_oem(_cfg())
    assert len(calls) == 4
    assert calls[0][0][-1] == "test -f /oem/install.bat"
    assert "tar czf /tmp/winpodx-sync/oem.tar.gz oem" in calls[1][0][-1]
    assert calls[3][0][1] == "-d"


def test_stop_oem_server_swallows_backend_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    def fail(*_args, **_kwargs):
        raise guest_sync.GuestSyncError("gone")

    monkeypatch.setattr(guest_sync, "_backend_exec", fail)
    assert guest_sync._stop_oem_server(_cfg()) is None


def test_stamp_retry_stops_after_success_without_real_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from winpodx.core import guest_sync

    writes = iter([False, False, True])
    sleeps = []
    monkeypatch.setattr(guest_sync, "write_guest_version", lambda *a, **k: next(writes))
    monkeypatch.setattr(guest_sync, "host_version", lambda: GuestVersion("1", "2"))
    monkeypatch.setattr("time.sleep", sleeps.append)
    assert guest_sync._write_stamp_with_retry(_cfg(), attempts=4, wait=0.25) is True
    assert sleeps == [0.25, 0.25]


def test_sync_guest_skips_unsupported_and_current(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    cfg = _cfg()
    cfg.pod.backend = "manual"
    assert guest_sync.sync_guest(cfg) == {"backend": "skipped (backend=manual not supported)"}
    monkeypatch.setattr(guest_sync, "guest_sync_needed", lambda cfg: False)
    assert guest_sync.sync_guest(_cfg()) == {"sync": "skipped (guest already current)"}


def test_sync_guest_aborts_after_failed_oem_pull(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    stopped = []
    monkeypatch.setattr(guest_sync, "_serve_oem", lambda cfg: None)
    monkeypatch.setattr(guest_sync, "_stop_oem_server", lambda cfg: stopped.append(cfg))
    monkeypatch.setattr(
        "winpodx.core.windows_exec.run_via_transport",
        lambda *a, **k: MagicMock(ok=False, stderr="hostile response", stdout=""),
    )
    results = guest_sync.sync_guest(_cfg(), force=True)
    assert results == {"oem_delivery": "failed: guest OEM pull failed: hostile response"}
    assert len(stopped) >= 1


def test_sync_guest_records_step_errors_and_skips_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync, provisioner
    from winpodx.core.windows_exec import WindowsExecError

    calls = {"n": 0}

    def transport(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return MagicMock(ok=True, rc=0, stdout="ok", stderr="")
        raise WindowsExecError("agent dropped")

    monkeypatch.setattr(guest_sync, "_serve_oem", lambda cfg: None)
    monkeypatch.setattr(guest_sync, "_stop_oem_server", lambda cfg: None)
    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", transport)
    monkeypatch.setattr(
        provisioner, "apply_windows_runtime_fixes", MagicMock(return_value={"rdp": "failed"})
    )
    results = guest_sync.sync_guest(_cfg(), force=True)
    assert results["urlacl"] == "failed: agent dropped"
    assert results["stamp"] == "skipped (a step failed; will retry next sync)"
    assert results["agent_restart"] == "failed: agent dropped"


def test_forced_sync_schedules_restart_over_freerdp_when_agent_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from winpodx.core import guest_sync, provisioner
    from winpodx.core.transport.freerdp import FreerdpTransport
    from winpodx.core.windows_exec import WindowsExecResult

    _agent_up(monkeypatch, up=False)
    monkeypatch.delenv("WINPODX_REQUIRE_AGENT", raising=False)
    monkeypatch.setattr("winpodx.core.transport.dispatch", FreerdpTransport)
    transport = MagicMock(return_value=WindowsExecResult(rc=0, stdout="", stderr=""))
    monkeypatch.setattr("winpodx.core.windows_exec.run_in_windows", transport)
    monkeypatch.setattr(guest_sync, "_serve_oem", lambda cfg: None)
    monkeypatch.setattr(guest_sync, "_stop_oem_server", lambda cfg: None)
    monkeypatch.setattr(
        provisioner, "apply_windows_runtime_fixes", MagicMock(return_value={"rdp": "ok"})
    )
    stamp = MagicMock()
    wait_back = MagicMock(return_value=True)
    monkeypatch.setattr(guest_sync, "_write_stamp_with_retry", stamp)
    monkeypatch.setattr(guest_sync, "_wait_agent_back", wait_back)
    monkeypatch.setattr(guest_sync, "uuid4", lambda: SimpleNamespace(hex="restart-id"))

    results = guest_sync.sync_guest(_cfg(), force=True)
    assert results["agent_restart"] == "ok"
    assert [call.kwargs["description"] for call in transport.call_args_list] == [
        "guest-sync-oem",
        "guest-sync-urlacl",
        "guest-sync-agent-restart",
    ]
    assert results["agent_back"] == results["stamp"] == "ok"
    wait_back.assert_called_once_with(_cfg(), restart_id="restart-id")
    stamp.assert_called_once_with(_cfg())


def test_wait_agent_back_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import agent, guest_sync

    attempts = {"n": 0}

    class _Client:
        def __init__(self, cfg):
            pass

        def health(self):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("settling")

    times = iter([0.0, 0.0, 0.1])
    monkeypatch.setattr(agent, "AgentClient", _Client)
    monkeypatch.setattr("time.monotonic", lambda: next(times))
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    assert guest_sync._wait_agent_back(_cfg(), timeout=15, interval=0) is True
    assert attempts["n"] == 2


def test_wait_agent_back_ignores_pre_restart_health(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import agent, guest_sync

    marker = MagicMock(
        side_effect=[
            agent.ExecResult(0, "", ""),
            agent.ExecResult(0, "other-id 2026-12-13T11:00:00.0000000Z", ""),
            agent.ExecResult(0, "restart-id malformed-time", ""),
            agent.ExecResult(0, "restart-id 2026-12-13T11:00:05.0000000Z\r\n", ""),
        ]
    )

    early = {"started_at": "2026-12-13T11:00:03.0000000Z"}
    health = MagicMock(
        side_effect=[
            agent.AgentUnavailableError("restarting"),
            early,
            early,
            early,
            early,
            early,
            {"started_at": "not a timestamp"},
            {"started_at": "2026-12-13T11:00:07.0000000Z"},
        ]
    )
    monkeypatch.setattr(agent, "AgentClient", lambda cfg: SimpleNamespace(health=health))
    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", marker)
    times = iter(range(8))
    monkeypatch.setattr("time.monotonic", lambda: next(times))
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)

    assert guest_sync._wait_agent_back(_cfg(), restart_id="restart-id", interval=1)
    assert marker.call_count == 4
    assert health.call_count == 8
    assert sleeps == [1] * 6


def test_wait_agent_back_rejects_healthy_agent_without_matching_completion(monkeypatch):
    from winpodx.core import agent, guest_sync

    client = MagicMock()
    marker = MagicMock(return_value=agent.ExecResult(0, "old-id 2026-12-13T11:00:05.0000000Z", ""))
    monkeypatch.setattr("winpodx.core.windows_exec.run_via_transport", marker)
    client.health.return_value = {"started_at": "2026-12-13T11:00:10.0000000Z"}
    monkeypatch.setattr(agent, "AgentClient", lambda cfg: client)
    times = iter([0, 0, 15])
    monkeypatch.setattr("time.monotonic", lambda: next(times))
    monkeypatch.setattr("time.sleep", lambda _: None)

    assert not guest_sync._wait_agent_back(_cfg(), restart_id="new-id", timeout=15)
    marker.assert_called_once()
    client.health.assert_called_once()
    client.exec.assert_not_called()


def test_wait_agent_back_reads_completion_over_freerdp_when_token_missing(monkeypatch, tmp_path):
    from winpodx.core import agent, guest_sync
    from winpodx.core.windows_exec import WindowsExecResult

    monkeypatch.delenv("WINPODX_REQUIRE_AGENT", raising=False)
    monkeypatch.setattr(agent, "token_path", lambda: tmp_path / "missing-token.txt")
    monkeypatch.setattr(
        agent.AgentClient, "health", lambda self: {"started_at": "2026-12-13T11:00:07.0000000Z"}
    )
    freerdp = MagicMock(
        return_value=WindowsExecResult(0, "restart-id 2026-12-13T11:00:05.0000000Z\r\n", "")
    )
    monkeypatch.setattr("winpodx.core.windows_exec.run_in_windows", freerdp)
    cfg = _cfg()

    assert guest_sync._wait_agent_back(cfg, restart_id="restart-id")
    freerdp.assert_called_once_with(
        cfg,
        guest_sync._READ_RESTART_MARKER_PS,
        description="guest-sync-restart-marker",
        timeout=60,
    )


def test_sync_restart_targets_agent_not_restart_helper() -> None:
    from winpodx.core.guest_sync import _RESTART_AGENT_SCRIPT

    # "restart-agent.ps1" itself matches the old "*agent.ps1*" predicate.
    assert "-like '*C:\\OEM\\agent.ps1*'" in _RESTART_AGENT_SCRIPT
    assert "$_.ProcessId -ne $PID" in _RESTART_AGENT_SCRIPT
    assert "Invoke-CimMethod -ClassName Win32_Process -MethodName Create" in _RESTART_AGENT_SCRIPT


def test_maybe_autosync_propagates_sync_precondition_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from winpodx.core import guest_sync

    _agent_up(monkeypatch)
    monkeypatch.setattr(guest_sync, "read_guest_version", lambda cfg: GuestVersion("old", "old"))
    monkeypatch.setattr(guest_sync, "host_version", lambda: GuestVersion("new", "new"))

    def fail(_cfg):
        raise guest_sync.GuestSyncError("oem missing")

    monkeypatch.setattr(guest_sync, "sync_guest", fail)
    with pytest.raises(guest_sync.GuestSyncError, match="oem missing"):
        maybe_autosync(_cfg())
