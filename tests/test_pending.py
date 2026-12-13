# SPDX-License-Identifier: MIT
"""Tests for utils.pending — partial-install resume marker (v0.2.1)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from winpodx.utils import pending


@pytest.fixture
def patched_config_dir(tmp_path, monkeypatch):
    """Redirect pending._path() to tmp_path so each test is isolated."""
    monkeypatch.setattr("winpodx.utils.pending.config_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _agent_settles_immediately(monkeypatch):
    """Report the guest agent as healthy on the first probe.

    ``pending.resume`` runs ``finish_provisioning``, whose soft agent-settle
    stage polls ``AgentTransport.health()`` 30 times at 2 s (provisioner.py:
    556-560). Nothing answers on 127.0.0.1:8765 under test, so each resume test
    paid the full 60 s. Stubbing only ``health`` keeps the real transport class
    intact for every other call.
    """
    from winpodx.core.transport.base import HealthStatus

    monkeypatch.setattr(
        "winpodx.core.transport.agent.AgentTransport.health",
        lambda self: HealthStatus(available=True, detail="stubbed in tests"),
    )


class TestHasPending:
    def test_returns_false_when_file_missing(self, patched_config_dir):
        assert pending.has_pending() is False

    def test_returns_true_when_file_has_valid_step(self, patched_config_dir):
        (patched_config_dir / ".pending_setup").write_text("wait_ready\n", encoding="utf-8")
        assert pending.has_pending() is True

    def test_ignores_garbage_lines(self, patched_config_dir):
        # Empty / unknown step IDs are ignored — only valid step IDs count.
        (patched_config_dir / ".pending_setup").write_text("\n# comment\nbogus\n", encoding="utf-8")
        assert pending.has_pending() is False


class TestAddStep:
    def test_records_step(self, patched_config_dir):
        pending.add_step("discovery")
        assert pending.list_pending() == ["discovery"]

    def test_idempotent(self, patched_config_dir):
        pending.add_step("discovery")
        pending.add_step("discovery")
        assert pending.list_pending() == ["discovery"]

    def test_preserves_canonical_order(self, patched_config_dir):
        pending.add_step("discovery")
        pending.add_step("wait_ready")
        assert pending.list_pending() == ["wait_ready", "discovery"]

    def test_ignores_invalid_step(self, patched_config_dir):
        pending.add_step("bogus")
        assert pending.list_pending() == []


class TestListPending:
    def test_returns_canonical_order(self, patched_config_dir):
        # Even if the file has them in random order, list_pending returns
        # them in the canonical (wait_ready, migrate, discovery) order.
        (patched_config_dir / ".pending_setup").write_text(
            "discovery\nwait_ready\nmigrate\n", encoding="utf-8"
        )
        assert pending.list_pending() == ["wait_ready", "migrate", "discovery"]

    def test_filters_unknown_steps(self, patched_config_dir):
        (patched_config_dir / ".pending_setup").write_text(
            "wait_ready\nbogus\ndiscovery\n", encoding="utf-8"
        )
        assert pending.list_pending() == ["wait_ready", "discovery"]


class TestRemoveStep:
    def test_removes_one_step_keeps_others(self, patched_config_dir):
        (patched_config_dir / ".pending_setup").write_text(
            "wait_ready\nmigrate\ndiscovery\n", encoding="utf-8"
        )
        pending.remove_step("migrate")
        assert pending.list_pending() == ["wait_ready", "discovery"]

    def test_deletes_file_when_last_step_removed(self, patched_config_dir):
        (patched_config_dir / ".pending_setup").write_text("wait_ready\n", encoding="utf-8")
        pending.remove_step("wait_ready")
        assert not (patched_config_dir / ".pending_setup").exists()


class TestResume:
    def test_no_op_when_no_pending(self, patched_config_dir):
        called = []
        pending.resume(printer=lambda s: called.append(s))
        assert called == []

    def test_runs_steps_in_canonical_order(self, patched_config_dir, monkeypatch):
        (patched_config_dir / ".pending_setup").write_text(
            "discovery\nwait_ready\nmigrate\n", encoding="utf-8"
        )

        with (
            patch(
                "winpodx.core.provisioner.wait_for_windows_responsive",
                return_value=True,
            ),
            patch(
                "winpodx.core.provisioner.apply_windows_runtime_fixes",
                return_value={
                    "max_sessions": "ok",
                    "rdp_timeouts": "ok",
                    "oem_runtime_fixes": "ok",
                    "multi_session": "ok",
                },
            ),
            patch("winpodx.core.discovery.discover_apps", return_value=[]),
            patch("winpodx.core.discovery.persist_discovered", return_value=[]),
            # The "migrate" step also runs guest_sync (maybe_autosync) so an
            # upgraded guest gets refreshed scripts. Patch it idempotent here.
            patch("winpodx.core.guest_sync.maybe_autosync", return_value=False),
        ):
            pending.resume(printer=lambda s: None)

        # All steps should be cleared on success.
        assert pending.list_pending() == []

    def test_migrate_step_runs_guest_sync(self, patched_config_dir):
        # The "migrate" pending step must invoke guest_sync (maybe_autosync) —
        # finish_provisioning's apply-fixes does NOT push refreshed guest
        # scripts, so without this an upgrade resumed via pending keeps stale
        # agent.ps1 / OEM scripts (0.6.0 item B follow-up).
        (patched_config_dir / ".pending_setup").write_text("migrate\n", encoding="utf-8")
        with (
            patch(
                "winpodx.core.provisioner.wait_for_windows_responsive",
                return_value=True,
            ),
            patch(
                "winpodx.core.provisioner.apply_windows_runtime_fixes",
                return_value={"max_sessions": "ok"},
            ),
            patch("winpodx.core.discovery.discover_apps", return_value=[]),
            patch("winpodx.core.discovery.persist_discovered", return_value=[]),
            patch("winpodx.core.guest_sync.maybe_autosync", return_value=True) as sync,
        ):
            pending.resume(printer=lambda s: None)
        sync.assert_called_once()
        assert "migrate" not in pending.list_pending()

    def test_migrate_step_left_pending_when_guest_restart_times_out(self, patched_config_dir):
        from winpodx.core.config import Config
        from winpodx.core.guest_sync import GuestVersion

        cfg = Config()
        cfg.pod.backend = "podman"
        cfg.pod.guest_autosync = True
        (patched_config_dir / ".pending_setup").write_text("migrate\n", encoding="utf-8")
        messages = []
        with (
            patch(
                "winpodx.core.provisioner.finish_provisioning",
                return_value={"wait_ready": "ok", "apply_fixes": {"max_sessions": "ok"}},
            ),
            patch("winpodx.core.config.Config.load", return_value=cfg),
            patch("winpodx.core.agent.AgentClient.health", return_value={"ok": True}),
            patch(
                "winpodx.core.guest_sync.read_guest_version",
                return_value=GuestVersion("1", "1"),
            ),
            patch("winpodx.core.guest_sync.host_version", return_value=GuestVersion("2", "2")),
            patch(
                "winpodx.core.guest_sync.sync_guest",
                return_value={"agent_restart": "ok", "agent_back": "failed: restart timed out"},
            ),
        ):
            pending.resume(printer=messages.append)
        # guest_sync failed -> migrate stays pending for the next resume.
        assert "migrate" in pending.list_pending()
        assert any("agent_back: failed: restart timed out" in line for line in messages)

    def test_stops_when_wait_ready_still_failing(self, patched_config_dir):
        (patched_config_dir / ".pending_setup").write_text(
            "wait_ready\nmigrate\ndiscovery\n", encoding="utf-8"
        )
        # Guest still booting → wait_ready returns False → migrate / discovery
        # should NOT run (they'd just fail too and waste time).
        with patch(
            "winpodx.core.provisioner.wait_for_windows_responsive",
            return_value=False,
        ):
            pending.resume(printer=lambda s: None)
        # All three steps still pending.
        assert pending.list_pending() == ["wait_ready", "migrate", "discovery"]
