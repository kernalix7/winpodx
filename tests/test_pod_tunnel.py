"""Managed ssh tunnel for a remote pod's loopback services."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path

import pytest

from winpodx.core.config import Config
from winpodx.core.pod import remote, tunnel


def _cfg(host: str = "pods@example.com:2222") -> Config:
    cfg = Config()
    cfg.pod.backend = "podman"
    cfg.pod.ssh_host = host
    cfg.pod.__post_init__()
    return cfg


class _FakeProc:
    def __init__(self, pid: int = 424242, rc: int | None = None):
        self.pid = pid
        self._rc = rc
        self.waited = False
        self.killed = False

    @property
    def returncode(self):
        return self._rc

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        self.waited = True
        self._rc = self._rc if self._rc is not None else 0
        return self._rc

    def kill(self):
        self.killed = True


class _StubSubprocess:
    """Only what :mod:`tunnel` uses, so patching Popen here leaves ``subprocess.run`` alone."""

    Popen = staticmethod(lambda *a, **k: pytest.fail("unexpected Popen"))
    DEVNULL = subprocess.DEVNULL
    PIPE = subprocess.PIPE
    STDOUT = subprocess.STDOUT
    TimeoutExpired = subprocess.TimeoutExpired
    CompletedProcess = subprocess.CompletedProcess


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    remote.reset_cache()
    tunnel._started.clear()
    monkeypatch.setattr(tunnel, "subprocess", _StubSubprocess)
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    monkeypatch.setattr(remote, "_agent_has_identities", lambda: True)
    yield
    remote.reset_cache()
    tunnel._started.clear()


# --- shape --------------------------------------------------------------------


def test_forwarded_ports_are_rdp_agent_smb_vnc():
    cfg = _cfg()
    assert tunnel.forwarded_ports(cfg) == [3390, 8765, 4445, 8007]
    cfg.rdp.port = 3399
    cfg.pod.vnc_port = 8017
    assert tunnel.forwarded_ports(cfg) == [3399, 8765, 4445, 8017]


def test_tunnel_command_forwards_each_port_to_the_pod_host_loopback(monkeypatch):
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    cmd = tunnel.tunnel_command(_cfg())
    assert cmd[0] == "ssh"
    assert "-N" in cmd
    assert "ExitOnForwardFailure=yes" in cmd
    assert "ServerAliveInterval=30" in cmd
    for port in (3390, 8765, 4445, 8007):
        assert f"127.0.0.1:{port}:127.0.0.1:{port}" in cmd
    assert cmd[-1] == "pods@example.com"
    assert cmd[cmd.index("-p") + 1] == "2222"


def test_tunnel_command_includes_identity_when_known(monkeypatch):
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: "/keys/pod")
    cmd = tunnel.tunnel_command(_cfg("pods@example.com"))
    assert cmd[cmd.index("-i") + 1] == "/keys/pod"


# --- liveness -----------------------------------------------------------------


def test_tunnel_pid_none_without_pid_file():
    assert tunnel.tunnel_pid(_cfg()) is None
    assert tunnel.tunnel_alive(_cfg()) is False


def test_tunnel_pid_ignores_a_stale_pid_naming_a_non_ssh_process():
    # Our own interpreter is alive but is not an ssh to the pod host.
    tunnel.pid_file(_cfg()).parent.mkdir(parents=True, exist_ok=True)
    tunnel.pid_file(_cfg()).write_text(f"{os.getpid()}\n")
    assert tunnel.tunnel_pid(_cfg()) is None


def test_tunnel_pid_ignores_a_dead_pid():
    tunnel.pid_file(_cfg()).parent.mkdir(parents=True, exist_ok=True)
    tunnel.pid_file(_cfg()).write_text("424242\n")
    assert tunnel.tunnel_pid(_cfg()) is None


def test_tunnel_process_rejects_zombies(monkeypatch):
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes

    def fake_read_text(self, *a, **k):
        if str(self) == f"/proc/{os.getpid()}/stat":
            return f"{os.getpid()} (ssh) Z 1 0 0 0 -1 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
        return real_read_text(self, *a, **k)

    def fake_read_bytes(self, *a, **k):
        if str(self) == f"/proc/{os.getpid()}/cmdline":
            return b"ssh\0-N\0pods@example.com\0"
        return real_read_bytes(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    assert tunnel._tunnel_process(os.getpid(), "pods@example.com") is False


def test_tunnel_process_accepts_our_ssh(monkeypatch):
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes

    def fake_read_text(self, *a, **k):
        if str(self) == f"/proc/{os.getpid()}/stat":
            return f"{os.getpid()} (ssh) S 1 0 0 0 -1 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
        return real_read_text(self, *a, **k)

    def fake_read_bytes(self, *a, **k):
        if str(self) == f"/proc/{os.getpid()}/cmdline":
            return b"/usr/bin/ssh\0-N\0pods@example.com\0"
        return real_read_bytes(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    assert tunnel._tunnel_process(os.getpid(), "pods@example.com") is True
    # ...but not when the destination differs (a stale pid file from another pod host)
    assert tunnel._tunnel_process(os.getpid(), "other@example.com") is False


# --- ensure / stop ------------------------------------------------------------


def test_ensure_tunnel_is_a_no_op_for_a_local_pod(monkeypatch):
    cfg = Config()
    cfg.pod.ssh_host = ""
    cfg.pod.__post_init__()
    monkeypatch.setattr(
        _StubSubprocess, "Popen", staticmethod(lambda *a, **k: pytest.fail("must not spawn ssh"))
    )
    assert tunnel.ensure_tunnel(cfg, running=True) is False
    tunnel.stop_tunnel(cfg)


def test_ensure_tunnel_stops_when_the_container_is_not_running(monkeypatch):
    cfg = _cfg()
    stopped: list[str] = []
    monkeypatch.setattr(tunnel, "stop_tunnel", lambda c: stopped.append("stopped"))
    assert tunnel.ensure_tunnel(cfg, running=False) is False
    assert stopped == ["stopped"]


def test_ensure_tunnel_probes_the_backend_when_not_told(monkeypatch):
    cfg = _cfg()

    class Backend:
        def is_running(self):
            return False

    import winpodx.core.pod.backend as pod_backend

    monkeypatch.setattr(pod_backend, "get_backend", lambda _cfg: Backend())
    monkeypatch.setattr(tunnel, "stop_tunnel", lambda c: None)
    assert tunnel.ensure_tunnel(cfg) is False


def test_ensure_tunnel_does_not_respawn_when_alive(monkeypatch):
    cfg = _cfg()
    monkeypatch.setattr(tunnel, "tunnel_alive", lambda c: True)
    monkeypatch.setattr(
        _StubSubprocess, "Popen", staticmethod(lambda *a, **k: pytest.fail("must not spawn ssh"))
    )
    assert tunnel.ensure_tunnel(cfg, running=True) is True


def test_ensure_tunnel_spawns_ssh_detached_and_records_the_pid(monkeypatch):
    cfg = _cfg()
    proc = _FakeProc(pid=777)
    calls: list[tuple[list[str], dict]] = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return proc

    monkeypatch.setattr(_StubSubprocess, "Popen", staticmethod(fake_popen))
    monkeypatch.setattr(tunnel, "_listening", lambda port: True)
    assert tunnel.ensure_tunnel(cfg, running=True) is True
    cmd, kwargs = calls[0]
    assert cmd == tunnel.tunnel_command(cfg)
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert tunnel.pid_file(cfg).read_text().strip() == "777"
    assert tunnel.log_file(cfg).exists()
    assert tunnel.tunnel_pid(cfg) is None  # not a real ssh process -> not "alive"
    tunnel._started.clear()


def test_ensure_tunnel_notices_ssh_dying_behind_a_foreign_listener(monkeypatch):
    # Port 3390 already answers (someone else's forward), so ssh exits a beat
    # later with ExitOnForwardFailure; that must be reported, not mistaken for success.
    cfg = _cfg()
    proc = _FakeProc(pid=780)

    def listening(port):
        proc._rc = 255  # ssh gives up once it sees the port is taken
        return True

    monkeypatch.setattr(_StubSubprocess, "Popen", staticmethod(lambda cmd, **kwargs: proc))
    monkeypatch.setattr(tunnel, "_listening", listening)
    assert tunnel.ensure_tunnel(cfg, running=True) is False
    assert not tunnel.pid_file(cfg).exists()
    assert 780 not in tunnel._started


def test_ensure_tunnel_forgets_a_tunnel_that_exits_at_once(monkeypatch):
    cfg = _cfg()
    proc = _FakeProc(pid=778, rc=255)
    monkeypatch.setattr(_StubSubprocess, "Popen", staticmethod(lambda cmd, **kwargs: proc))
    assert tunnel.ensure_tunnel(cfg, running=True) is False
    assert not tunnel.pid_file(cfg).exists()
    assert 778 not in tunnel._started


def test_stop_tunnel_signals_and_reaps_own_child(monkeypatch):
    cfg = _cfg()
    proc = _FakeProc(pid=779)
    tunnel._started[779] = proc  # type: ignore[index]
    tunnel.pid_file(cfg).parent.mkdir(parents=True, exist_ok=True)
    tunnel.pid_file(cfg).write_text("779\n")
    sent: list[int] = []
    monkeypatch.setattr(tunnel.os, "kill", lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(tunnel, "tunnel_pid", lambda c: 779 if not proc.waited else None)
    tunnel.stop_tunnel(cfg)
    assert sent == [signal.SIGTERM]
    assert proc.waited
    assert not tunnel.pid_file(cfg).exists()
    assert 779 not in tunnel._started


def test_stop_tunnel_removes_a_stale_pid_file_without_killing_anything(monkeypatch):
    cfg = _cfg()
    tunnel.pid_file(cfg).parent.mkdir(parents=True, exist_ok=True)
    tunnel.pid_file(cfg).write_text(f"{os.getpid()}\n")  # a live non-ssh process
    monkeypatch.setattr(
        tunnel.os,
        "kill",
        lambda pid, sig: pytest.fail("must not signal") if sig != 0 else None,
    )
    tunnel.stop_tunnel(cfg)
    assert not tunnel.pid_file(cfg).exists()
