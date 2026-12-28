# SPDX-License-Identifier: MIT
"""``winpodx doctor`` -- diagnose common winpodx state issues (#255 PR 6).

Read-only diagnostic. Walks a small set of checks for things that
commonly leave users stuck (half-installed state, orphan containers,
stale autostart entries, broken deps) and prints a per-check report
with a severity tag and the suggested next command.

Output format mirrors ``apt`` / ``brew doctor``:

    [OK]   freerdp 3.x present at /usr/bin/xfreerdp3
    [WARN] tray autostart entry references missing binary
           Suggested: winpodx uninstall && winpodx setup
    [FAIL] container winpodx-windows exists but config is missing
           Suggested: winpodx uninstall --purge --yes

By default doctor never mutates state -- the suggested commands are
printed for the user to copy. With ``--fix`` doctor additionally runs an
idempotent auto-remediation for every finding that carries a known fixer
(see ``_FIXERS``), then re-probes that single check and reports whether it
is now ``fixed`` or ``still failing``. Findings with no registered fixer
are reported as "no auto-fix available". Each fixer is a no-op when the
underlying state is already healthy.

Exit codes:
    0 -- no FAIL findings (warnings may be present)
    1 -- one or more FAIL findings

Designed to be cheap (< 2 s on a healthy install): every subprocess
probe has a short timeout, and the network never gets touched.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable

from winpodx.core.i18n import tr
from winpodx.core.pod.remote import runtime_env

# Oldest FreeRDP 3.x without the RemoteApp/RAIL window-mapping bugs that leave
# an app connected but its window never shown (#546). 3.5.x and earlier are
# affected; warn (not fail) below this, since the binary still works otherwise.
# The value itself lives in ``winpodx.core.rdp`` (imported lazily at the check,
# matching this module's style) so the launcher warning (#785) and this check
# can never disagree about where the floor sits.


@dataclass(frozen=True)
class Finding:
    severity: str  # "ok" | "warn" | "fail"
    title: str
    detail: str = ""
    suggestion: str = ""
    # When set, ``--fix`` looks this id up in ``_FIXERS`` and runs the
    # registered remediation for warn/fail findings. ``None`` means "no
    # auto-fix available" -- doctor only prints the suggestion.
    fix_id: str | None = None

    def severity_tag(self) -> str:
        return {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]"}.get(self.severity, "[?]   ")


def handle_doctor(args: argparse.Namespace) -> None:
    """Run all checks + print the report. Exit 1 on any FAIL finding.

    Flags
    -----
    --json   Serialise the Finding list to JSON (severity, title, detail,
             suggestion, fix_id) instead of the human-readable report.
    --quick  Skip slow probes (container health / guest exec) and run only
             the cheap local checks: freerdp, x11 (resolved without opening
             an X client), kvm, backend-on-PATH,
             config-state, pending-setup, autostart, initialized-flag,
             stale-locks, missing-desktop-entries.
             Useful for quick pre-flight checks where a 10-second timeout
             on ``podman ps`` would be disruptive.
    --fix    After collecting findings, run an idempotent remediation for
             every warn/fail finding that carries a registered fixer
             (``fix_id`` in ``_FIXERS``), then re-probe that single check
             and report ``fixed`` / ``still failing``. Findings without a
             fixer report "no auto-fix available". Each fixer is a no-op
             when the state is already healthy. Implies the slow probes
             so guest-touching fixes (dead-agent, oem-drift) are reachable.
    """
    emit_json: bool = getattr(args, "json", False)
    quick: bool = getattr(args, "quick", False)
    do_fix: bool = getattr(args, "fix", False)

    findings = _collect_findings(quick=quick, do_fix=do_fix)

    if emit_json:
        import json

        payload = [
            {
                "severity": f.severity,
                "title": f.title,
                "detail": f.detail,
                "suggestion": f.suggestion,
                "fix_id": f.fix_id,
            }
            for f in findings
            if f is not None
        ]
        print(json.dumps(payload, indent=2))
        fail_count = sum(1 for f in findings if f is not None and f.severity == "fail")
        if fail_count:
            sys.exit(1)
        return

    print()
    print("=== WinPodX doctor ===")
    if quick and not do_fix:
        print(tr("(--quick: container-health probe skipped)"))
    print()
    fail_count = 0
    warn_count = 0
    for f in findings:
        if f is None:
            continue
        if f.severity == "fail":
            fail_count += 1
        elif f.severity == "warn":
            warn_count += 1
        print(f"{f.severity_tag()} {f.title}")
        if f.detail:
            print(f"        {f.detail}")
        if f.suggestion:
            print(tr("        Suggested: {suggestion}").format(suggestion=f.suggestion))

    if do_fix:
        fail_count, warn_count = _run_fixes(findings)

    print()
    if fail_count:
        print(
            tr("Summary: {fail_count} FAIL, {warn_count} WARN").format(
                fail_count=fail_count, warn_count=warn_count
            )
        )
        sys.exit(1)
    elif warn_count:
        print(
            tr("Summary: {warn_count} WARN, no FAIL — WinPodX is mostly OK.").format(
                warn_count=warn_count
            )
        )
    else:
        print(tr("Summary: all checks passed."))


def _collect_findings(*, quick: bool, do_fix: bool) -> list[Finding]:
    """Run every check and return the (non-None) findings.

    ``--fix`` implies the slow probes regardless of ``--quick`` so the
    guest-touching fixers (dead-agent, oem-drift) actually have a finding
    to act on.
    """
    findings: list[Finding] = []

    # --- cheap / always-on checks ---
    findings.append(_check_install_source())
    findings.extend(_check_preflight())
    findings.append(_check_freerdp())
    findings.append(_check_x11(quick=quick))
    findings.append(_check_kvm())
    findings.append(_check_rootless_subid())
    findings.append(_check_compose_provider())
    findings.extend(_check_container_backend())
    findings.extend(_check_remote_pod())
    findings.append(_check_host_ports())
    findings.append(_check_config_state())
    findings.append(_check_pending_setup())
    findings.append(_check_autostart_entry())
    findings.append(_check_initialized_flag())
    findings.append(_check_stale_locks())
    findings.append(_check_missing_desktop_entries())

    # --- slow probes (container health / guest exec): skipped by --quick,
    # but forced on by --fix so the guest-touching fixers are reachable. ---
    if not quick or do_fix:
        findings.extend(_check_container_health())
        findings.append(_check_agent_health())
        findings.append(_check_oem_drift())

    return [f for f in findings if f is not None]


def _check_preflight() -> list[Finding]:
    """Report the same blockers and warnings shown before setup and first boot."""
    from winpodx.core.config import Config
    from winpodx.setup_wizard.host_state import inspect_preflight

    cfg = Config.load() if Config.path().exists() else Config()
    report = inspect_preflight(cfg)
    findings = [
        Finding("fail", f"preflight: {issue.key}", suggestion=issue.detail)
        for issue in report.failures
    ]
    findings.extend(
        Finding("warn", f"preflight: {issue.key}", detail=issue.detail) for issue in report.warnings
    )
    return findings


# -----------------------------------------------------------------------
# Individual checks. Each returns a single Finding or a list of them.
# -----------------------------------------------------------------------


def _check_install_source() -> Finding:
    try:
        from winpodx.utils.install_source import detect

        src = detect()
    except Exception as e:  # noqa: BLE001
        return Finding("warn", "install source detection failed", detail=str(e))
    if src.kind == "unknown":
        return Finding(
            "warn",
            "install source not detected",
            detail=src.label,
            suggestion="Reinstall via curl install.sh or your distro's package manager.",
        )
    return Finding("ok", f"install source: {src.label}")


def _check_freerdp() -> Finding:
    # Delegate to winpodx.utils.deps.check_freerdp so doctor sees the same
    # set of native binaries and the Flatpak fallback as the launcher.
    from winpodx.utils.deps import check_freerdp

    dep = check_freerdp()
    if dep.found:
        # Best-effort version string for the human reader; a failure to run
        # --version doesn't downgrade the finding (binary exists, that's the
        # signal we care about for doctor).
        # Shared with the launcher (winpodx.core.rdp) so both agree and the
        # probe runs once. Doing it here meant splitting a Flatpak launcher
        # string wrong, so no version was ever detected on Flatpak hosts and
        # the RAIL warning below never fired (#785).
        from winpodx.core.rdp import FREERDP_RAIL_FLOOR as _FREERDP_RAIL_FLOOR
        from winpodx.core.rdp import freerdp_version

        ver = freerdp_version()
        version_line = f"FreeRDP version {'.'.join(str(p) for p in ver)}" if ver else ""
        # Old FreeRDP 3.x RAIL: 3.5.x and earlier have window-ordering bugs that
        # leave a RemoteApp connected but its window never mapped (only
        # "xf_Pointer: Invalid appWindow" spam) -- see #546 (Ubuntu/Budgie 24.04
        # ships FreeRDP 3.5.1 via apt). Advisory only: the binary works for
        # full-desktop / many apps, so this is a warn, not a fail.
        if ver is not None and ver[0] == 3 and ver < _FREERDP_RAIL_FLOOR:
            shown = ".".join(str(p) for p in ver)
            floor = ".".join(str(p) for p in _FREERDP_RAIL_FLOOR)
            return Finding(
                "warn",
                f"freerdp {shown} is old; RemoteApp windows may not appear (#546)",
                detail=version_line,
                suggestion=(
                    f"Upgrade FreeRDP to >= {floor} (newer distro package / PPA), or run "
                    "the winpodx AppImage, which bundles a newer FreeRDP. Symptom: the "
                    "app connects but no window appears ('Invalid appWindow' in stderr)."
                ),
            )
        return Finding("ok", f"freerdp present at {dep.path}", detail=version_line)
    return Finding(
        "fail",
        "freerdp not found on PATH",
        detail=dep.note or "Looked for xfreerdp, SDL FreeRDP and the FreeRDP Flatpak.",
        suggestion="Install via your distro package manager (freerdp / freerdp3 / freerdp-x11).",
    )


def _check_x11(quick: bool = False) -> Finding:
    """#911: explain why Windows RemoteApp windows may not appear.

    Uses the shared ``display.x11`` resolver. Full mode probes with a real Xlib handshake
    so authentication failures are not mislabelled as a missing XWayland
    bridge; ``--quick`` stays probe-free (no X client is opened) and only
    reports the resolved environment. Every X11 problem is advisory: Windows
    VM setup and agent-only CLI operations do not need X11, so this never
    returns a ``fail`` finding, and there is deliberately no fixer — WinPodX
    never installs or starts an X11 bridge.

    An unverified result is reported as a warn, never as OK: remote
    (SSH/TCP) displays are not probed over the network, and hosts without a
    native Xlib (Flatpak-only) cannot be verified from here.
    """
    from winpodx.display.x11 import resolve_x11_environment

    x11 = resolve_x11_environment(probe=not quick)
    display = x11.env.get("DISPLAY", "")
    detail_display = f"DISPLAY={display}" if display else ""
    if x11.usable is True:
        detail = (
            tr("DISPLAY={display} (recovered from the Wayland session)").format(display=display)
            if x11.recovered
            else detail_display
        )
        return Finding("ok", tr("X11 display accessible"), detail=detail)
    if x11.problem == "missing":
        return Finding(
            "warn",
            tr("no X11 display configured"),
            detail=tr(
                "Windows VM setup, agent-only CLI, and native Wayland RemoteApp with "
                "SDL3 FreeRDP do not need X11. When using xfreerdp, RemoteApp windows "
                "need an X11/XWayland bridge for this user session."
            ),
            suggestion=tr(
                "If using xfreerdp, set up the X11 bridge for your session "
                "(WinPodX does not install or start one) and re-run `winpodx doctor` — "
                "see 'Wayland and X11' in docs/INSTALL.md."
            ),
        )
    if x11.problem == "authentication":
        return Finding(
            "warn",
            tr("X11 display rejected authentication"),
            detail=tr(
                "{detail_display} answered but failed the X authority check. This is an "
                "authentication problem, not a missing XWayland bridge; XAUTHORITY "
                "must match the running X server."
            ).format(detail_display=detail_display),
            suggestion=tr(
                "Fix the X authority for this session (correct XAUTHORITY / cookie) "
                "and re-run `winpodx doctor`."
            ),
        )
    if x11.problem == "unreachable":
        return Finding(
            "warn",
            tr("X11 display present but not reachable"),
            detail=tr(
                "{detail_display} is configured but no X server answered; the local "
                "bridge (XWayland / xwayland-satellite) may not be running."
            ).format(detail_display=detail_display),
            suggestion=tr("Start your session's X11 bridge and re-run `winpodx doctor`."),
        )
    # problem == "unverified", or a present-but-unprobed --quick result:
    # never report either as OK.
    return Finding(
        "warn",
        tr("X11 display not verified"),
        detail=(
            tr(
                "{detail_display} could not be verified from here: it points at a "
                "remote display, or no native Xlib is available (for example a "
                "Flatpak-only host). WinPodX does not probe remote displays over "
                "the network."
            ).format(detail_display=detail_display)
            if x11.problem == "unverified"
            else tr("(not probed: --quick opens no X client)")
        ),
        suggestion=tr(
            "Windows apps will use this display as configured; run full "
            "`winpodx doctor` (without --quick) on a session with a local "
            "display for a real handshake check."
        ),
    )


def _check_kvm() -> Finding:
    from winpodx.core.config import Config
    from winpodx.core.pod import remote

    try:
        cfg = Config.load()
    except Exception:  # noqa: BLE001 — config issues are reported by their own check
        cfg = None
    if cfg is not None and remote.is_remote(cfg):
        return _check_pod_host_kvm(cfg)
    # Delegate to winpodx.utils.deps.check_kvm so doctor keys off the same
    # /dev/kvm signal as the setup wizard + GUI Quick Start.
    from winpodx.utils.deps import check_kvm

    dep = check_kvm()
    if dep.found:
        return Finding("ok", f"{dep.path} present")
    return Finding(
        "fail",
        "/dev/kvm not present",
        detail=(
            "Hardware virtualization is disabled, missing kvm module, "
            "or your user lacks the kvm group."
        ),
        suggestion=(
            "Run `winpodx setup-host --apply` (fixes the kvm group + module "
            "load via one pkexec prompt); if /dev/kvm is still absent, enable "
            "VT-x / AMD-V (SVM) in your BIOS/UEFI."
        ),
    )


def _check_rootless_subid() -> Finding | None:
    """Rootless podman needs /etc/subuid + /etc/subgid entries for the user.

    A renamed account (entries left under the old name), or a never-configured
    host, makes rootless podman unable to create the container — surfacing as a
    cryptic ``Error: no container with name ... found`` at pod start (#580).
    Flag it clearly here, pointing at the existing one-shot fixer. Only relevant
    for the podman backend; ``None`` (skipped) otherwise.
    """
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
        if cfg.pod.backend != "podman":
            return None
        from winpodx.core.pod import remote

        if remote.is_remote(cfg):
            # /etc/subuid on the pod host can't be read from here; rootless
            # podman there answering the backend probe is the real test.
            return None
    except Exception:  # noqa: BLE001 — config issues are reported by their own check
        return None

    try:
        from winpodx.setup_wizard.host_state import detect_host_state

        state = detect_host_state()
    except Exception:  # noqa: BLE001 — never let a probe crash doctor
        return None

    if state.subuid_configured and state.subgid_configured:
        return Finding("ok", "rootless subuid/subgid configured")

    missing = ", ".join(
        path
        for path, ok in (
            ("/etc/subuid", state.subuid_configured),
            ("/etc/subgid", state.subgid_configured),
        )
        if not ok
    )
    return Finding(
        "fail",
        f"rootless podman id-mapping missing ({missing})",
        detail=(
            "Rootless Podman can't create the container without a subuid/subgid "
            "range for your user — pod start fails with 'no container ... found'. "
            "Common after renaming your account (the entries keep the old name)."
        ),
        suggestion="Run `winpodx setup-host --apply` to add the entries via one pkexec prompt.",
    )


def _check_compose_provider() -> Finding | None:
    """Podman needs a compose provider to create the Windows container.

    winpodx creates the container via compose (never a bare ``podman run``),
    but the standalone ``podman-compose`` binary ships separately from
    ``podman`` itself. Without it, container
    creation silently no-ops and the failure only surfaces later as a cryptic
    ``no such container "winpodx-windows"`` from `pod wait-ready` (#753).
    Shares ``utils.deps.find_podman_compose`` with ``setup_cmd``'s and
    ``backend.podman``'s probes so doctor's verdict matches what setup and
    pod start will actually do -- including finding a Homebrew-installed
    ``podman-compose`` that's off ``$PATH`` (#765, #725). Only relevant for
    the podman backend; the docker backend's ``docker compose`` plugin ships
    with the docker CLI and isn't separately probed by setup_cmd either, so
    it's skipped (``None``) here too.
    """
    try:
        from winpodx.core.config import Config

        if Config.load().pod.backend != "podman":
            return None
    except Exception:  # noqa: BLE001 — config issues are reported by their own check
        return None

    from winpodx.utils.deps import check_compose_provider, find_podman_compose

    if check_compose_provider("podman"):
        podman_compose = find_podman_compose()
        if shutil.which("podman-compose"):
            return Finding("ok", "compose provider: podman-compose")
        # Found off PATH (e.g. a Homebrew install on an immutable distro like
        # Bazzite) -- say where, so a user debugging the tray Pod>Start
        # no-op (#725) can see it was found via a non-PATH probe (#765).
        return Finding(
            "ok",
            f"compose provider: podman-compose ({os.path.dirname(podman_compose)})",
        )

    return Finding(
        "warn",
        "no compose provider found for podman",
        detail=(
            "winpodx creates the Windows container via compose; without "
            "podman-compose or the `podman compose` plugin, container creation "
            "silently fails and later surfaces as 'no such container ...' (#753)."
        ),
        suggestion=(
            "Debian/Ubuntu: sudo apt install podman-compose | "
            "Fedora: sudo dnf install podman-compose | "
            "openSUSE: sudo zypper install podman-compose | "
            "already installed via Homebrew? put its bin dir on PATH "
            '(`eval "$(brew shellenv)"`) | '
            "fallback: pipx install podman-compose"
        ),
    )


def _check_container_backend() -> list[Finding]:
    """Probe the configured backend + verify it resolves."""
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
    except Exception as e:  # noqa: BLE001
        return [Finding("warn", "config could not be loaded", detail=str(e))]

    backend = cfg.pod.backend
    if backend == "manual":
        return [Finding("ok", "backend = manual (no container management)")]
    path = shutil.which(backend)
    if path is None:
        return [
            Finding(
                "fail",
                f"configured backend {backend!r} not on PATH",
                suggestion=(
                    f"Install {backend} or change backend via `winpodx config set pod.backend ...`."
                ),
            )
        ]
    return [Finding("ok", f"backend {backend!r} at {path}")]


def _check_pod_host_kvm(cfg) -> Finding:
    """`/dev/kvm` + virtualization on the pod host of a remote pod."""
    from winpodx.core.pod import remote

    snapshot = remote.facts(cfg)
    if snapshot is None:
        return Finding("warn", "pod host not reachable over ssh — /dev/kvm not probed")
    if not snapshot.dev_kvm_present:
        return Finding(
            "fail",
            f"/dev/kvm not present on pod host {cfg.pod.ssh_host}",
            detail="Hardware virtualization is disabled or the kvm module is not loaded there.",
            suggestion=(
                f"On {cfg.pod.ssh_host}: load the kvm module and enable VT-x / AMD-V (SVM) "
                "in its firmware."
            ),
        )
    if not snapshot.dev_kvm_readable:
        return Finding(
            "fail",
            f"/dev/kvm on pod host {cfg.pod.ssh_host} is not readable by the ssh user",
            suggestion=(
                f"On {cfg.pod.ssh_host}: add the user to the kvm group or grant read/write "
                "on /dev/kvm."
            ),
        )
    if not snapshot.virtualization:
        return Finding(
            "fail",
            f"CPU virtualization (vmx/svm) not reported on pod host {cfg.pod.ssh_host}",
            suggestion="Enable VT-x / AMD-V (SVM) in the pod host's firmware.",
        )
    return Finding("ok", f"/dev/kvm present and usable on pod host {cfg.pod.ssh_host}")


def _check_remote_pod() -> list[Finding]:
    """Remote pod: ssh reachability, podman as a remote client, identity, tunnel."""
    from winpodx.core.config import Config
    from winpodx.core.pod import remote, tunnel

    try:
        cfg = Config.load()
    except Exception:  # noqa: BLE001
        return []
    if cfg.pod.backend not in ("podman", "docker") or not remote.is_remote(cfg):
        return []
    findings: list[Finding] = []
    target = remote.ssh_target(cfg)
    destination = target.destination if target else cfg.pod.ssh_host

    snapshot = remote.facts(cfg)
    if snapshot is None:
        hint = ""
        try:
            probe = remote.run_ssh(cfg, "true", timeout=15)
            hint = remote.explain_runtime_failure(probe.stderr) or probe.stderr.strip()
        except Exception as e:  # noqa: BLE001 — never let a probe crash doctor
            hint = str(e)
        findings.append(
            Finding(
                "fail",
                f"pod host {destination} not reachable over ssh",
                detail=hint or "BatchMode ssh (key auth, known host) failed.",
                suggestion=(
                    f"Connect once by hand (`ssh {destination}`), or set "
                    "`winpodx config set pod.ssh_identity <key file>`."
                ),
            )
        )
        return findings
    findings.append(
        Finding(
            "ok",
            f"pod host {destination} reachable ({snapshot.machine}, "
            f"{snapshot.mem_total_gb:.0f} GiB RAM, uid {snapshot.uid})",
        )
    )

    identity = remote.ssh_identity(cfg)
    findings.append(
        Finding(
            "ok" if identity else "warn",
            f"ssh identity: {identity}" if identity else "ssh identity: ssh-agent only",
            detail=""
            if identity
            else (
                "podman's ssh client uses agent keys alone unless CONTAINER_SSHKEY is set "
                "and no default key was accepted; set pod.ssh_identity if podman cannot "
                "authenticate."
            ),
        )
    )

    runtime = shutil.which(cfg.pod.backend)
    if runtime is not None:
        proc = None
        hint = ""
        try:
            proc = subprocess.run(
                [runtime, "ps", "--all", "--quiet"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                env=runtime_env(cfg),
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            hint = str(e)
        if proc is None:
            findings.append(
                Finding("fail", f"{cfg.pod.backend} did not answer for the pod host", detail=hint)
            )
        elif proc.returncode != 0:
            findings.append(
                Finding(
                    "fail",
                    f"{cfg.pod.backend} cannot reach the pod host's runtime",
                    detail=remote.explain_runtime_failure(proc.stderr) or proc.stderr.strip(),
                )
            )
        else:
            findings.append(
                Finding("ok", f"{cfg.pod.backend} talks to {destination} as a remote client")
            )

    if _pod_running(cfg):
        if tunnel.tunnel_alive(cfg):
            findings.append(
                Finding(
                    "ok",
                    "ssh tunnel up — " + ", ".join(str(p) for p in tunnel.forwarded_ports(cfg)),
                )
            )
        else:
            tail = ""
            try:
                lines = tunnel.log_file(cfg).read_text(encoding="utf-8", errors="replace")
                tail = "\n".join(lines.splitlines()[-5:])
            except OSError:
                pass
            findings.append(
                Finding(
                    "warn",
                    "pod running on the pod host but the local ssh tunnel is not up",
                    detail=tail,
                    suggestion="Run `winpodx pod status` (it re-establishes the tunnel).",
                )
            )
    return findings


def _check_host_ports() -> Finding | None:
    """#754: winpodx's required host ports (RDP/VNC/agent/SMB) held by something else.

    Common on Ubuntu, where GNOME's built-in Remote Desktop defaults to
    ``127.0.0.1:3390`` -- the same port winpodx's RDP config defaults to.
    Only relevant for the podman/docker backends (manual publishes no ports
    of its own). Short-circuits to ok when winpodx's own pod is already
    running: it's the thing holding those ports, not a conflict.
    """
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
    except Exception:  # noqa: BLE001 — config issues are reported by their own check
        return None
    if cfg.pod.backend not in ("podman", "docker"):
        return None
    if _pod_running(cfg):
        return Finding("ok", "pod running — ports held by winpodx itself")

    try:
        from winpodx.core.pod.ports import check_host_ports, format_port_conflict_error

        conflicts = check_host_ports(cfg)
    except Exception as e:  # noqa: BLE001 — never let a probe crash doctor
        return Finding("warn", "could not probe host ports", detail=str(e))

    if not conflicts:
        return Finding("ok", "required host ports are free")
    return Finding(
        "warn",
        f"{len(conflicts)} required host port(s) already in use",
        detail=format_port_conflict_error(conflicts),
        suggestion="Free the port(s), or reconfigure winpodx to use different ones.",
    )


def _check_config_state() -> Finding:
    """Detect half-installed state: binary present but config missing,
    or vice versa."""
    from winpodx.core.config import Config

    config_path = Config.path()
    binary_path = shutil.which("winpodx")
    if binary_path and not config_path.exists():
        return Finding(
            "warn",
            "winpodx binary present but config missing",
            detail=f"binary: {binary_path}; expected config: {config_path}",
            suggestion=(
                "Run `winpodx setup` (or `winpodx gui` for the graphical first-run prompt)."
            ),
        )
    if config_path.exists() and not binary_path:
        return Finding(
            "fail",
            "config present but winpodx binary not on PATH",
            detail=f"config: {config_path}; PATH binary: missing",
            suggestion="Reinstall WinPodX via curl install.sh or your distro's package manager.",
        )
    if not binary_path and not config_path.exists():
        return Finding(
            "warn",
            "WinPodX not installed (binary + config both absent)",
            suggestion="Install via `curl ... install.sh | bash` or distro package manager.",
        )
    return Finding("ok", "binary + config both present")


def _check_container_health() -> list[Finding]:
    """Check whether a container exists and matches what config expects."""
    try:
        from winpodx.core.config import Config
    except Exception:  # noqa: BLE001
        return []
    try:
        cfg = Config.load()
    except Exception:  # noqa: BLE001
        return []
    if cfg.pod.backend not in ("podman", "docker"):
        return []
    runtime = shutil.which(cfg.pod.backend)
    if runtime is None:
        return []
    try:
        result = subprocess.run(
            [runtime, "ps", "-a", "--format", "{{.Names}}\t{{.State}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=runtime_env(cfg),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return [
            Finding(
                "warn",
                f"could not query {cfg.pod.backend} ps",
                suggestion=f"Check that {cfg.pod.backend} is functional.",
            )
        ]

    findings: list[Finding] = []
    container_name = cfg.pod.container_name
    found = False
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name, state = parts[0], parts[1]
        if name == container_name:
            found = True
            findings.append(Finding("ok", f"container {container_name} state: {state.lower()}"))
            break
    if not found:
        findings.append(
            Finding(
                "warn",
                f"container {container_name} not found",
                detail=(
                    "Config references a container that doesn't exist "
                    "(may be intentional if you haven't run setup yet)."
                ),
                suggestion="Run `winpodx pod start` or `winpodx setup` to create it.",
            )
        )
    return findings


def _check_pending_setup() -> Finding:
    """Half-installed marker from install.sh -- means a prior install
    didn't finish wait-ready / migrate / discovery."""
    from winpodx.utils.paths import config_dir

    pending = config_dir() / ".pending_setup"
    if not pending.exists():
        return Finding("ok", "no pending install steps")
    try:
        steps = pending.read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        steps = []
    return Finding(
        "warn",
        f"pending setup steps detected ({len(steps)} item(s))",
        detail=", ".join(steps) if steps else "(marker present but empty)",
        suggestion=(
            "Run any `winpodx <cmd>` to auto-resume, or `winpodx pod wait-ready` to retry manually."
        ),
    )


def _check_autostart_entry() -> Finding:
    """Tray autostart entry referencing a missing binary is a common
    leftover after a botched uninstall."""
    from winpodx.utils.paths import config_dir

    autostart = config_dir().parent / "autostart" / "winpodx-tray.desktop"
    if not autostart.exists():
        return Finding("ok", "no autostart entry (or none expected)")
    binary = shutil.which("winpodx")
    if binary is None:
        return Finding(
            "fail",
            "autostart entry references a missing winpodx binary",
            detail=str(autostart),
            suggestion="Run `winpodx uninstall` to clean up the autostart entry.",
        )
    return Finding("ok", "autostart entry present and binary resolves")


def _check_initialized_flag() -> Finding:
    """First-run prompt fires when cfg.pod.initialized is False. Surface
    as info so users know whether the prompt is expected on next run."""
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
    except Exception:  # noqa: BLE001
        return Finding("warn", "could not read initialized flag (config load failed)")
    if cfg.pod.initialized:
        return Finding("ok", "cfg.pod.initialized = true (no first-run prompt expected)")
    return Finding(
        "warn",
        "cfg.pod.initialized = false (first-run prompt will fire on next CLI/GUI launch)",
        suggestion="Run `winpodx setup` to silence the prompt and provision the guest.",
    )


# -----------------------------------------------------------------------
# Remediable checks. Each sets ``fix_id`` on the warn/fail Finding so
# ``--fix`` can dispatch the matching fixer in ``_FIXERS``.
# -----------------------------------------------------------------------


def _dead_lock_files() -> list:
    """Return the run-dir ``.cproc`` files whose recorded PID is dead.

    A ``.cproc`` is a winapps-compatible process marker: ``<app>.cproc``
    in ``~/.local/share/winpodx/run/`` containing the FreeRDP child PID. A
    marker whose PID is no longer a live FreeRDP process we spawned is stale
    (the session died without the reaper cleaning up, or the PID was reused)
    and is safe to purge. Liveness is decided by
    ``process.is_freerdp_pid`` -- the same single-source-of-truth check the
    session reaper uses -- so a dead PID *and* a reused-by-something-else PID
    both count as stale.
    """
    from winpodx.core.process import is_freerdp_pid
    from winpodx.utils.paths import data_dir

    run_dir = data_dir() / "run"
    if not run_dir.exists():
        return []
    dead = []
    for path in sorted(run_dir.glob("*.cproc")):
        try:
            raw = path.read_text(encoding="utf-8").strip()
            pid = int(raw) if raw else None
        except (OSError, ValueError):
            # Unreadable / malformed marker -- treat as stale (no live PID).
            dead.append(path)
            continue
        if pid is None or not is_freerdp_pid(pid):
            dead.append(path)
    return dead


def _check_stale_locks() -> Finding:
    """Stale ``.cproc`` lock files (dead owning PID) in the run dir.

    Host-only -- unit-testable. Auto-fixable via ``stale_locks``.
    """
    dead = _dead_lock_files()
    if not dead:
        return Finding("ok", "no stale lock files in run dir")
    return Finding(
        "warn",
        f"{len(dead)} stale lock file(s) in run dir (dead owning PID)",
        detail=", ".join(p.name for p in dead),
        suggestion="Run `winpodx doctor --fix` to purge them.",
        fix_id="stale_locks",
    )


def _desktop_entry_path(app) -> "object":
    """Installed ``.desktop`` path for an app (matches ``install_desktop_entry``)."""
    from winpodx.utils.paths import applications_dir

    return applications_dir() / f"winpodx-{app.name}.desktop"


def _apps_missing_desktop_entries() -> list:
    """Return AppInfo objects that have no ``.desktop`` file installed.

    Skips apps the user has hidden: hiding an app deliberately removes its
    ``.desktop`` entry (see ``core.app.set_app_hidden``), so a hidden app
    legitimately has none. Counting those as "missing" made ``doctor`` flag
    every app the user cleaned out of the launcher and offer ``--fix`` to
    re-register them — which would silently un-hide them all (#535).
    """
    from winpodx.core.app import list_available_apps

    missing = []
    for app in list_available_apps():
        if getattr(app, "hidden", False):
            continue
        if not _desktop_entry_path(app).exists():
            missing.append(app)
    return missing


def _desktop_shortcut_missing() -> bool:
    """True if the "Windows Desktop" launcher shortcut (#769) needs installing.

    Either it isn't there, or it carries a bare ``Exec=winpodx …`` a
    stripped-PATH launcher can't resolve (#779) — re-installing fixes both.
    """
    from winpodx.desktop.entry import DESKTOP_SHORTCUT_STEM, _winpodx_exe
    from winpodx.utils.paths import applications_dir

    shortcut = applications_dir() / f"{DESKTOP_SHORTCUT_STEM}.desktop"
    if not shortcut.exists():
        return True
    if not _winpodx_exe().startswith("/"):
        return False
    program = _entry_exec_program(shortcut)
    return bool(program) and not program.startswith("/")


def _entry_exec_program(entry_path) -> str:
    """First token of an installed entry's ``Exec=`` line ("" when unreadable)."""
    try:
        for line in entry_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Exec="):
                # The key-file string escapes are removed before Exec quoting.
                escapes = {"s": " ", "t": "\t", "n": "\n", "r": "\r", "\\": "\\"}
                command = re.sub(r"\\([stnr\\])", lambda m: escapes[m[1]], line[5:]).lstrip()
                if command.startswith('"'):
                    quoted = re.match(r'^"((?:\\.|[^"\\])*)"(?:\s|$)', command, re.DOTALL)
                    return re.sub(r'\\(["`$\\])', r"\1", quoted[1]) if quoted else ""
                parts = command.split(maxsplit=1)
                return parts[0] if parts else ""
    except OSError:
        return ""
    return ""


def _apps_with_bare_exec() -> list:
    """Return apps whose installed entry launches a bare, non-absolute command.

    A DE that runs launchers as systemd transient units strips PATH, so an
    ``Exec=winpodx …`` entry dies with "Could not find the program 'winpodx'"
    (#779). Entries written before the fix carry that bare name; re-installing
    them stamps the absolute path in. Only reported when we can actually
    resolve an absolute path now, so there is nothing to churn otherwise.
    """
    from winpodx.core.app import list_available_apps
    from winpodx.desktop.entry import _winpodx_exe

    if not _winpodx_exe().startswith("/"):
        return []
    stale = []
    for app in list_available_apps():
        if getattr(app, "hidden", False):
            continue
        entry = _desktop_entry_path(app)
        if not entry.exists():
            continue  # counted by _apps_missing_desktop_entries instead
        program = _entry_exec_program(entry)
        if program and not program.startswith("/"):
            stale.append(app)
    return stale


def _check_missing_desktop_entries() -> Finding:
    """Apps in the index with no installed ``.desktop`` file, plus the
    "Windows Desktop" launcher shortcut (#769) if it's missing, plus entries
    whose ``Exec=`` is a bare command a stripped-PATH launcher can't find
    (#779).

    Host-only -- unit-testable. Auto-fixable via ``missing_desktop_entries``.
    """
    try:
        missing = _apps_missing_desktop_entries()
    except Exception as e:  # noqa: BLE001
        return Finding("warn", "could not enumerate apps", detail=str(e))
    try:
        stale = _apps_with_bare_exec()
    except Exception:  # noqa: BLE001 -- advisory only, never fail the check
        stale = []
    shortcut_missing = _desktop_shortcut_missing()
    if not missing and not stale and not shortcut_missing:
        return Finding("ok", "all registered apps have desktop entries")
    parts = []
    if missing:
        parts.append(f"{len(missing)} app(s) missing a desktop entry")
    if stale:
        parts.append(f"{len(stale)} entry(s) with a non-absolute Exec")
    if shortcut_missing:
        parts.append("desktop shortcut missing")
    return Finding(
        "warn",
        ", ".join(parts),
        detail=", ".join(a.name for a in (missing + stale)),
        suggestion="Run `winpodx doctor --fix` (or `winpodx app install <name>`) to re-register.",
        fix_id="missing_desktop_entries",
    )


def _pod_running(cfg) -> bool:
    """True when the configured container exists and is in the running state."""
    if cfg.pod.backend not in ("podman", "docker"):
        return False
    runtime = shutil.which(cfg.pod.backend)
    if runtime is None:
        return False
    try:
        result = subprocess.run(
            [runtime, "ps", "-a", "--format", "{{.Names}}\t{{.State}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=runtime_env(cfg),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name, state = parts[0], parts[1]
        if name == cfg.pod.container_name and state.lower() == "running":
            return True
    return False


def _check_agent_health() -> Finding:
    """Dead agent: pod is RUNNING but the in-guest agent ``/health`` is down.

    Guest-touching -- smoke-gated. Auto-fixable via ``dead_agent`` (kick the
    in-guest ``WinpodxAgentKeepAlive`` keep-alive task / agent-restart path).
    Only flagged when the pod is actually running; a stopped pod is a
    different (expected) state handled by the container-health check.
    """
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
    except Exception:  # noqa: BLE001
        return None  # type: ignore[return-value]
    if not _pod_running(cfg):
        return None  # type: ignore[return-value]
    try:
        from winpodx.core.agent import AgentClient

        AgentClient(cfg).health()
    except Exception as e:  # noqa: BLE001
        return Finding(
            "fail",
            "pod is running but the guest agent /health is down",
            detail=str(e),
            suggestion=(
                "Run `winpodx doctor --fix` to kick the keep-alive, or `winpodx pod restart`."
            ),
            fix_id="dead_agent",
        )
    return Finding("ok", "guest agent /health responding")


def _check_oem_drift() -> Finding:
    """OEM-version drift: host ``oem_bundle`` stamp newer than the guest's.

    Guest-touching -- smoke-gated. Auto-fixable via ``oem_drift`` (run
    ``guest_sync.maybe_autosync`` / ``sync_guest``). Mirrors
    ``guest_sync.guest_sync_needed`` but reports info rather than syncing.
    """
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
    except Exception:  # noqa: BLE001
        return None  # type: ignore[return-value]
    if cfg.pod.backend not in ("podman", "docker"):
        return None  # type: ignore[return-value]
    if not _pod_running(cfg):
        return None  # type: ignore[return-value]
    try:
        from winpodx.core.guest_sync import host_version, read_guest_version

        guest = read_guest_version(cfg)
        host = host_version()
    except Exception as e:  # noqa: BLE001
        return Finding("warn", "could not read guest version stamp", detail=str(e))
    if guest is None:
        # No stamp -> fresh / pre-stamp pod. maybe_autosync deliberately does
        # NOT sync here (it would race first-boot), so this is not a drift
        # finding -- report OK and let the normal start path stamp it.
        return Finding("ok", "guest version stamp absent (fresh/pre-stamp pod)")
    if guest.oem_bundle == host.oem_bundle:
        return Finding("ok", f"guest version current ({guest.oem_bundle})")
    return Finding(
        "warn",
        "guest is older than the host (oem-version drift)",
        detail=f"guest oem_bundle={guest.oem_bundle}, host oem_bundle={host.oem_bundle}",
        suggestion="Run `winpodx doctor --fix` to sync, or `winpodx guest sync --force`.",
        fix_id="oem_drift",
    )


# -----------------------------------------------------------------------
# Fixers. Each is idempotent + a no-op when the state is already healthy
# (the re-probe after dispatch confirms). Return (ok, message).
# -----------------------------------------------------------------------


def _fix_stale_locks() -> tuple[bool, str]:
    """Purge run-dir ``.cproc`` files whose owning PID is dead. Host-only."""
    dead = _dead_lock_files()
    if not dead:
        return True, "no stale lock files to purge"
    purged = 0
    for path in dead:
        try:
            path.unlink(missing_ok=True)
            purged += 1
        except OSError as e:
            return False, f"failed to remove {path.name}: {e}"
    return True, f"purged {purged} stale lock file(s)"


def _fix_missing_desktop_entries() -> tuple[bool, str]:
    """Re-register desktop entries for apps that are missing one, and
    re-install the "Windows Desktop" launcher shortcut (#769) if it's
    missing too. Host-only.

    Reuses the existing desktop-entry install path, which restores the entry,
    icon, and ``Open with`` candidates without selecting a host default.
    Explicit default registration remains opt-in through
    ``winpodx app install <name> --mime``. Each install is idempotent, so
    re-running against an already-installed app is harmless.
    """
    try:
        missing = _apps_missing_desktop_entries()
    except Exception as e:  # noqa: BLE001
        return False, f"could not enumerate apps: {e}"
    try:
        stale = _apps_with_bare_exec()
    except Exception:  # noqa: BLE001 -- best-effort repair, never block the fix
        stale = []
    shortcut_missing = _desktop_shortcut_missing()
    if not missing and not stale and not shortcut_missing:
        return True, "no missing desktop entries"

    from winpodx.desktop.entry import install_desktop_entry, install_desktop_shortcut
    from winpodx.desktop.icons import update_icon_cache

    registered = 0
    failed: list[str] = []
    for app in missing + stale:
        try:
            install_desktop_entry(app)
            registered += 1
        except Exception as e:  # noqa: BLE001
            failed.append(f"{app.name} ({e})")
    if shortcut_missing:
        try:
            install_desktop_shortcut()
        except Exception as e:  # noqa: BLE001
            failed.append(f"desktop shortcut ({e})")
    # Refresh the icon cache once after the batch (cheap, idempotent).
    try:
        update_icon_cache()
    except Exception:  # noqa: BLE001 -- cache refresh is best-effort
        pass
    if failed:
        return False, f"re-registered {registered}, failed: {', '.join(failed)}"
    suffix = " + desktop shortcut" if shortcut_missing else ""
    return True, f"re-registered {registered} desktop entry(ies){suffix}"


# PowerShell: start the keep-alive watchdog task now. The task itself is
# idempotent (it relaunches agent.ps1 only when none is running -- it never
# kills a healthy agent), so triggering it on a healthy guest is a no-op.
_KICK_KEEPALIVE_PS = (
    "Start-ScheduledTask -TaskName 'WinpodxAgentKeepAlive' "
    "-ErrorAction SilentlyContinue; "
    "Write-Output 'keepalive-kicked'"
)


def _fix_dead_agent() -> tuple[bool, str]:
    """Kick the guest keep-alive to revive a dead agent. Guest-touching.

    Triggers the in-guest ``WinpodxAgentKeepAlive`` scheduled task (run it
    now) over the transport. With the agent down, ``run_via_transport``
    falls back to FreeRDP RemoteApp, so the kick still reaches the guest.
    The keep-alive task is idempotent (relaunches the agent only when none
    is running), so this is a no-op against a healthy agent. Then poll
    ``/health`` to confirm the agent came back.
    """
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
    except Exception as e:  # noqa: BLE001
        return False, f"config load failed: {e}"
    if cfg.pod.backend not in ("podman", "docker"):
        return False, f"backend {cfg.pod.backend!r} has no guest agent"

    from winpodx.core.windows_exec import WindowsExecError, run_via_transport

    try:
        run_via_transport(cfg, _KICK_KEEPALIVE_PS, timeout=60, description="doctor-fix-agent-kick")
    except WindowsExecError as e:
        return False, f"could not reach guest to kick keep-alive: {e}"

    # Confirm the agent answers /health again before declaring success.
    from winpodx.core.guest_sync import _wait_agent_back

    if _wait_agent_back(cfg, timeout=120):
        return True, "keep-alive kicked; agent /health is back"
    return False, "keep-alive kicked but agent did not return within 120s"


def _fix_oem_drift() -> tuple[bool, str]:
    """Sync the guest when the host OEM bundle is newer. Guest-touching.

    Delegates to ``guest_sync.maybe_autosync`` (honours ``guest_autosync``
    and is a no-op when the guest is already current). ``maybe_autosync``
    gates on agent health + only syncs a present-and-older stamp, so this is
    safe to run unconditionally.
    """
    try:
        from winpodx.core.config import Config

        cfg = Config.load()
    except Exception as e:  # noqa: BLE001
        return False, f"config load failed: {e}"
    from winpodx.core.guest_sync import GuestSyncError, maybe_autosync

    try:
        synced = maybe_autosync(cfg)
    except GuestSyncError as e:
        return False, f"guest sync failed: {e}"
    if synced:
        return True, "guest synced to host version"
    return True, "guest already current (no sync needed)"


# fix_id -> fixer callable. Adding a remediable check is two edits: set
# ``fix_id`` on the warn/fail Finding it returns, and register the fixer here.
_FIXERS: dict[str, Callable[[], tuple[bool, str]]] = {
    "stale_locks": _fix_stale_locks,
    "missing_desktop_entries": _fix_missing_desktop_entries,
    "dead_agent": _fix_dead_agent,
    "oem_drift": _fix_oem_drift,
}

# fix_id -> the check function used to re-probe after a fix. Re-running the
# single check confirms ``fixed`` vs ``still failing`` without re-walking the
# whole report.
_REPROBES: dict[str, Callable[[], Finding | None]] = {
    "stale_locks": _check_stale_locks,
    "missing_desktop_entries": _check_missing_desktop_entries,
    "dead_agent": _check_agent_health,
    "oem_drift": _check_oem_drift,
}


def _run_fixes(findings: list[Finding]) -> tuple[int, int]:
    """Dispatch fixers for remediable findings, re-probe, and report.

    Iterates the collected findings; for each warn/fail finding it either
    dispatches the registered fixer (and re-runs that single check to
    confirm) or notes that no auto-fix is available. Returns the
    ``(fail_count, warn_count)`` recomputed from the post-fix state so the
    summary + exit code reflect what remains broken.
    """
    remediable = [f for f in findings if f.severity in ("warn", "fail")]
    print()
    print(tr("=== auto-fix (--fix) ==="))
    if not remediable:
        print(tr("Nothing to fix -- no warn/fail findings."))
        return 0, 0

    for f in remediable:
        if f.fix_id is None or f.fix_id not in _FIXERS:
            print(tr("[skip] {title}: no auto-fix available").format(title=f.title))
            continue
        fixer = _FIXERS[f.fix_id]
        try:
            ok, message = fixer()
        except Exception as e:  # noqa: BLE001
            print(tr("[fail] {title}: fixer raised: {error}").format(title=f.title, error=e))
            continue

        # Re-probe the single check to confirm the post-fix state.
        reprobe = _REPROBES.get(f.fix_id)
        resolved = ok
        if reprobe is not None:
            after = reprobe()
            resolved = after is None or after.severity == "ok"

        if resolved:
            print(tr("[fixed] {title}: {message}").format(title=f.title, message=message))
        else:
            print(tr("[still failing] {title}: {message}").format(title=f.title, message=message))

    # Recompute counts from a fresh probe of the remediable checks so the
    # summary reflects the post-fix reality (host-only fixes re-probe
    # cheaply; guest-touching re-probes hit the agent once).
    fail_count = 0
    warn_count = 0
    for f in findings:
        if f.fix_id in _REPROBES:
            after = _REPROBES[f.fix_id]()
            sev = after.severity if after is not None else "ok"
        else:
            sev = f.severity
        if sev == "fail":
            fail_count += 1
        elif sev == "warn":
            warn_count += 1
    return fail_count, warn_count
