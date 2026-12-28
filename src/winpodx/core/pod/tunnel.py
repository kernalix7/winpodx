# SPDX-License-Identifier: MIT
"""Managed ssh port-forward for a remote pod's loopback services.

dockur publishes RDP, the guest agent, SMB and VNC on the pod host's
``127.0.0.1`` only -- deliberately, the agent is plain HTTP. For a remote pod
that loopback lives on another machine, so every ``127.0.0.1`` address in
winpodx would point at nothing here. This module keeps one ``ssh -N -L``
process alive that maps the pod host's ports onto this host's loopback while
the container runs, and tears it down when it doesn't.

Why it isn't simply left up: ``start_pod`` bind-tests these same local ports
before starting the container (#754) and refuses to start behind anything
holding them -- including our own forward.

The tunnel is OpenSSH, so ``~/.ssh/config`` applies (ControlMaster,
ProxyJump, ...); only ``pod.ssh_host`` / ``pod.ssh_identity`` are added.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import time
from pathlib import Path

from winpodx.backend._hostenv import host_env
from winpodx.core.agent import AGENT_PORT
from winpodx.core.config import Config
from winpodx.core.guest_disk import SMB_HOST_PORT
from winpodx.core.pod import remote
from winpodx.utils.paths import state_dir

log = logging.getLogger(__name__)

_ESTABLISH_TIMEOUT = 5.0
_STOP_TIMEOUT = 5.0

# Popen handles of tunnels this process started, so a stop can reap them
# instead of leaving a zombie that ``os.kill(pid, 0)`` would call alive.
_started: dict[int, subprocess.Popen[bytes]] = {}


def forwarded_ports(cfg: Config) -> list[int]:
    """Loopback ports mapped 1:1 between the pod host and this host."""
    return [cfg.rdp.port, AGENT_PORT, SMB_HOST_PORT, cfg.pod.vnc_port]


def pid_file(cfg: Config) -> Path:
    return state_dir() / "tunnel.pid"


def log_file(cfg: Config) -> Path:
    return state_dir() / "tunnel.log"


def _tunnel_process(pid: int, destination: str) -> bool:
    """True when ``pid`` is a live ssh process forwarding to ``destination``.

    Guards against a stale pid file naming a recycled pid: the command line
    must be ssh with our destination in it, and a zombie doesn't count.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        # State is the first field after the "(comm)" parenthesis pair.
        if stat.rpartition(")")[2].split()[0] == "Z":
            return False
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (OSError, IndexError):
        return False
    return bool(argv) and argv[0].rsplit(b"/", 1)[-1] == b"ssh" and destination.encode() in argv


def tunnel_pid(cfg: Config) -> int | None:
    """Pid of this host's live tunnel to the pod host, or None."""
    target = remote.ssh_target(cfg)
    if target is None:
        return None
    try:
        pid = int(pid_file(cfg).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return pid if _tunnel_process(pid, target.destination) else None


def tunnel_alive(cfg: Config) -> bool:
    return tunnel_pid(cfg) is not None


def tunnel_command(cfg: Config) -> list[str]:
    """The ``ssh -N -L ...`` command line for this pod."""
    target = remote.ssh_target(cfg)
    if target is None:
        raise remote.RemoteError("pod.ssh_host is not set")
    args = [
        "-N",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
    ]
    for port in forwarded_ports(cfg):
        args += ["-L", f"127.0.0.1:{port}:127.0.0.1:{port}"]
    return ["ssh", *remote.ssh_base_args(cfg), *args, target.destination]


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def ensure_tunnel(cfg: Config, *, running: bool | None = None) -> bool:
    """Forward the pod host's ports here while the container runs; down otherwise.

    ``running`` is the container state when the caller already knows it;
    None probes the backend. Returns True when a tunnel is up.
    """
    if not remote.is_remote(cfg):
        return False
    if running is None:
        from winpodx.core.pod.backend import get_backend

        try:
            running = get_backend(cfg).is_running()
        except Exception as e:  # noqa: BLE001 -- an unprobeable backend is "not running"
            log.debug("tunnel: backend probe failed: %s", e)
            running = False
    if not running:
        stop_tunnel(cfg)
        return False
    if tunnel_alive(cfg):
        return True

    cmd = tunnel_command(cfg)
    try:
        pid_file(cfg).parent.mkdir(parents=True, exist_ok=True)
        with log_file(cfg).open("ab") as err:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err,
                start_new_session=True,
                env=host_env(),
            )
    except OSError as e:
        log.warning("could not start the ssh tunnel to the pod host: %s", e)
        return False
    pid_file(cfg).write_text(f"{proc.pid}\n", encoding="ascii")
    _started[proc.pid] = proc
    log.info("ssh tunnel to the pod host starting (pid %d)", proc.pid)

    # ExitOnForwardFailure makes ssh exit at once if a local port is taken;
    # otherwise the listeners appear within a few hundred ms. Wait for the
    # first one so a status probe right after this doesn't miss the tunnel.
    deadline = time.monotonic() + _ESTABLISH_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log.warning(
                "ssh tunnel to the pod host exited immediately (rc=%s); see %s",
                proc.returncode,
                log_file(cfg),
            )
            _forget(cfg, proc)
            return False
        if _listening(cfg.rdp.port):
            # Someone else's forward on the same port makes ssh exit a beat
            # later (ExitOnForwardFailure); give it that beat so the failure
            # is reported now rather than on the next call.
            time.sleep(0.3)
            if proc.poll() is not None:
                log.warning(
                    "ssh tunnel to the pod host exited immediately (rc=%s); see %s",
                    proc.returncode,
                    log_file(cfg),
                )
                _forget(cfg, proc)
                return False
            return True
        time.sleep(0.1)
    return proc.poll() is None


def stop_tunnel(cfg: Config) -> None:
    """Terminate this host's tunnel to the pod host, if any."""
    if not remote.is_remote(cfg):
        return
    pid = tunnel_pid(cfg)
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        proc = _started.pop(pid, None)
        if proc is not None:
            try:
                proc.wait(timeout=_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=_STOP_TIMEOUT)
        else:
            deadline = time.monotonic() + _STOP_TIMEOUT
            while time.monotonic() < deadline and tunnel_pid(cfg) is not None:
                time.sleep(0.05)
        log.info("ssh tunnel to the pod host closed")
    try:
        pid_file(cfg).unlink(missing_ok=True)
    except OSError:
        pass


def _forget(cfg: Config, proc: subprocess.Popen[bytes]) -> None:
    _started.pop(proc.pid, None)
    try:
        pid_file(cfg).unlink(missing_ok=True)
    except OSError:
        pass
