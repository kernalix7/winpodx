# SPDX-License-Identifier: MIT
"""Pod lifecycle: start_pod / stop_pod."""

from __future__ import annotations

import logging
from collections.abc import Callable

from winpodx.core.config import Config
from winpodx.core.pod import tunnel
from winpodx.core.pod.backend import PodState, PodStatus, get_backend
from winpodx.core.pod.ports import check_host_ports, format_port_conflict_error

log = logging.getLogger(__name__)


def start_pod(cfg: Config, *, on_warning: Callable[[str], None] | None = log.warning) -> PodStatus:
    """Start the pod and wait for RDP; log advisories unless a caller handles them."""
    from winpodx.setup_wizard.host_state import inspect_ram_preflight

    report = inspect_ram_preflight(cfg)
    if not report.ready:
        error = report.failures[0].detail
        log.error("Refusing to start the pod: %s", error)
        return PodStatus(state=PodState.ERROR, error=error)
    if on_warning is not None:
        for issue in report.warnings:
            on_warning(issue.detail)

    # Authoritative gate: an existing compose.yaml is reused as-is, and tray /
    # GUI / maintenance call start_pod directly, so validating only at compose
    # generation would still let a mismatched patched image reach the guest.
    from winpodx.core.pod.disguise import DisguiseImageError, validate_disguise_image

    try:
        validate_disguise_image(cfg)
    except DisguiseImageError as e:
        log.error("Refusing to start the pod: %s", e)
        return PodStatus(state=PodState.ERROR, error=str(e))

    backend = get_backend(cfg)

    # #754: probe for host port conflicts (e.g. GNOME Remote Desktop already
    # holding 127.0.0.1:3390 on Ubuntu) before handing off to the backend --
    # otherwise this fails silently inside `podman-compose up` and the user
    # just sees an hour-long boot timeout with no diagnostics. Skip the
    # preflight when the pod is already running/paused: it's the one holding
    # its own ports at that point, not a conflict.
    try:
        already_up = backend.is_running()
    except Exception as e:
        log.error("Failed to probe pod state before start: %s", e)
        return PodStatus(state=PodState.ERROR, error=str(e))

    if not already_up:
        # A tunnel left over from a container that died on its own would
        # hold the very ports this preflight bind-tests (#754); it is ours,
        # and the container is down, so close it first.
        tunnel.stop_tunnel(cfg)
        conflicts = check_host_ports(cfg)
        if conflicts:
            msg = format_port_conflict_error(conflicts)
            log.error(msg)
            return PodStatus(state=PodState.ERROR, error=msg)

    try:
        backend.start()
    except Exception as e:
        log.error("Failed to start pod: %s", e)
        return PodStatus(state=PodState.ERROR, error=str(e))

    # Remote pod: the container's loopback ports live on the pod host; bring
    # them here before anything probes 127.0.0.1.
    tunnel.ensure_tunnel(cfg, running=True)

    try:
        ready = backend.wait_for_ready(timeout=cfg.pod.boot_timeout)
    except Exception as e:
        log.error("wait_for_ready failed: %s", e)
        return PodStatus(state=PodState.ERROR, error=str(e))

    if ready:
        return PodStatus(state=PodState.RUNNING, ip=cfg.rdp.ip)
    return PodStatus(state=PodState.STARTING, ip=cfg.rdp.ip)


def stop_pod(cfg: Config) -> PodStatus:
    """Stop the Windows pod."""
    backend = get_backend(cfg)
    try:
        backend.stop()
    except Exception as e:
        log.error("Failed to stop pod: %s", e)
        return PodStatus(state=PodState.ERROR, error=str(e))
    tunnel.stop_tunnel(cfg)
    return PodStatus(state=PodState.STOPPED)
