# SPDX-License-Identifier: MIT
"""Post-upgrade migration wizard for winpodx.

Invoked automatically by ``install.sh`` when an existing winpodx
installation is detected, or manually via ``winpodx migrate``. Shows
version-specific release notes for versions the user has skipped over
and optionally triggers app discovery so the new dynamic-discovery
feature (v0.1.8+) populates the menu immediately.

Version tracking lives in ``~/.config/winpodx/installed_version.txt``.
The first install after v0.1.8 writes that file; earlier installs had
no tracker, so a missing file combined with an existing
``winpodx.toml`` is treated as a pre-tracker upgrade (baseline 0.1.7).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from winpodx import __version__
from winpodx.core.i18n import tr
from winpodx.core.pod.remote import runtime_env
from winpodx.utils.paths import config_dir

# Marker-file hardening (Wave 2 audit L2): cap read size and regex-validate
# content so a crafted or corrupted ``installed_version.txt`` cannot hang
# the wizard or inject garbage into the version-comparison path.
_MAX_MARKER_BYTES = 64
_MARKER_VERSION_RE = re.compile(r"^\d+(\.\d+){0,3}[a-zA-Z0-9.+_-]*$")

# Per-version release highlights shown to users upgrading from an earlier
# version. Add new entries at the top when cutting a release. Keep each
# note user-facing, not developer-facing — three to six bullets max.
_VERSION_NOTES: dict[str, list[str]] = {
    "0.4.0": [
        "Fresh installs now use a SHA-pinned container image, so dockur's "
        ":latest pushes cannot trigger unsolicited recreates. Existing image "
        "values are preserved; run `winpodx setup --update-image` once to replace "
        "an older :latest value with an official digest pin.",
        "No more PowerShell console flashes anywhere. The WinpodxAgent "
        "HKCU\\Run entry wrapped under wscript+"
        "hidden-launcher.vbs; legacy flashing fallbacks removed; install.bat "
        "ASCII-only so Windows Script Host doesn't choke on em-dashes; "
        "install.bat's `reg add` replaced with PowerShell Set-ItemProperty so "
        "cmd-quoting can't garble the registry value.",
        "Fresh installs honestly wait for Windows. check_rdp_port now does a "
        "real X.224 handshake instead of TCP-accept, so QEMU slirp accepting "
        "forwards mid-ISO-download no longer fakes 'RDP port open'. "
        "wait_for_windows_responsive returns True with a logged warning if "
        "/health doesn't come up within 60s -- install.sh proceeds via FreeRDP "
        "fallback instead of deadlocking phase 3 for the full 60-minute cap.",
        "Multi-session activation is hands-free. `winpodx pod apply-fixes` and "
        "migrate auto-activate rdprrap if it isn't already on; if ServiceDll "
        "is already patched, the marker is reconciled without cycling "
        "TermService (so the agent doesn't get killed for nothing). New "
        "runtime activator rdprrap-activate.ps1 survives the TermService "
        "restart it triggers; install.bat delegates to the same script for "
        "OEM-time activation -- single source of truth.",
        "App discovery is consistent across first-boot races. Guest-side "
        "readiness gate (waits for AppXSvc + Start Menu .lnk count to "
        "stabilize), host-side transport readiness (waits for agent /health "
        "or RDP), and host-side retry-on-empty. Default discovery timeout "
        "bumped 120s to 180s.",
        "Discovery error classification fixed. ERRINFO_LOGOFF_BY_USER and "
        "ERRINFO_RPC_INITIATED_DISCONNECT no longer mislabeled as 'Pod Not "
        "Running' in the GUI -- new session_disconnected kind with a Retry "
        "dialog instead of a misleading 'Start Pod' prompt.",
        "install.sh more robust. install.bat's per-file copy now verifies + "
        "writes diagnostics to C:\\winpodx\\setup.log; HKCU\\Run uses an "
        "existence-gated PowerShell registration with a flash-but-working "
        "fallback; install.bat ends by spawning the agent directly (HKCU\\Run "
        "only fires once per logon, so registering it doesn't help the "
        "current session).",
        "SELinux + Fedora. `winpodx pod start` no longer fails with "
        "lsetxattr: operation not permitted. The OEM bind mount now copies "
        "into a user-owned ~/.config/winpodx/oem/ so Podman's :Z relabeling "
        "works regardless of install method. bundle_dir() marker check "
        "tightened from any() to all() so partial leftovers don't hijack "
        "path resolution. (Thanks @pgarciaq.)",
        "migrate works on RTM-suffixed pods (0.3.0-RTM1 etc.). Version parser "
        "now extracts leading digits per dot-segment; previously 0.3.0-RTM1 "
        "lex-compared less than 0.3.0, dropping the apply chain entirely.",
        "New docs/design/LIFECYCLE.md (en + ko) -- end-to-end process reference "
        "covering install, Sysprep, migrate, apply chain, multi-session "
        "activation, image pinning, discovery, transport selection, and 7 "
        "common recovery scenarios.",
        "Contributing policy: AI-tool co-author trailers (Cursor, Claude, "
        "Copilot, etc.) are now banned in commit messages. See "
        "CONTRIBUTING.md.",
    ],
    "0.3.1": [
        "Multi-session RDP auto-activates on `winpodx pod apply-fixes` "
        "(and migrate). The 'Select a session to reconnect to' dialog "
        "that appeared on every multi-app launch when rdprrap activation "
        "had failed at OEM time is now self-healed without container "
        "recreate. RDP sessions briefly disconnect (~10 s) during first-"
        "migration activation; subsequent applies are no-ops.",
        "`winpodx pod multi-session on` works at runtime — spawns a "
        "detached activator that survives the TermService restart it "
        "triggers. Existing pods get the activator script staged via "
        "`apply-fixes` (vbs_launchers step pushes it).",
        "install.bat consolidates ~80 lines of inline rdprrap install/"
        "verify/marker logic onto rdprrap-activate.ps1 — single source "
        "of truth shared by OEM-time and runtime activation paths. "
        "OEM bundle 16 → 18.",
        "migrate no longer skips apply-fixes on RTM-suffixed pods. "
        "Version parser was treating `0.3.0-RTM1` as `(0, 3)` instead of "
        "`(0, 3, 0)`, dropping the apply-fixes step. Stale `< 0.1.9` "
        "gate on the cross-version path also removed — chain is "
        "idempotent so it's safe to always run.",
    ],
    "0.3.0": [
        "HTTP guest agent — host→guest commands now ride a bearer-authed "
        "/exec endpoint inside Windows. PowerShell window flashes on "
        "every command are gone.",
        "New `winpodx check` CLI runs nine health probes (pod / RDP / "
        "agent / round-trip / in-guest summary / OEM / disk / …) with "
        "OK / WARN / FAIL / SKIP and per-probe duration. `--json` for "
        "scripting. The GUI Info page mirrors it as a live Health card.",
        "Sidebar transport indicators — small `A` (agent) and `R` (RDP) "
        "dots beside the pod chip turn green/red live so you can see at "
        "a glance which channel the next launch will use.",
        "Modular core split: pod lifecycle, password rotation, "
        "discovery, and host→guest RPC are now separate packages "
        "behind a Transport ABC, with the self-heal-apply loop (the "
        "source of the previous PS-window storm) deleted entirely.",
        "Container recreate required for the in-guest agent to land — "
        "old pods keep working via the FreeRDP fallback channel.",
    ],
    "0.1.9": [
        "The 14 bundled app profiles were dropped — the app menu now populates "
        "from the apps actually installed in your Windows guest.",
        "First pod boot auto-fires `winpodx app refresh` so the menu fills in "
        "without user intervention.",
        "New `Info` page in the GUI + expanded `winpodx info` CLI showing "
        "System / Display / Dependencies / Pod / Config in one snapshot.",
        "Fixed: `winpodx app refresh` on Windows (script transport rewritten "
        "from `podman cp C:/...` — which can't reach the Windows VM's virtual "
        "disk — to a stdin pipe into `powershell -Command -`).",
        "Fixed: RDP unreachable after host suspend / long idle. WinPodX now "
        "auto-restarts TermService when VNC is alive but RDP isn't.",
    ],
    "0.1.8": [
        "Dynamic Windows-app discovery (scan + register apps installed on the container).",
        "New CLI: `winpodx app refresh`",
        "New GUI: 'Refresh Apps' button on the Apps page",
        "UWP / MSIX apps supported via RemoteApp (launch via AUMID)",
        "Migration wizard: `winpodx migrate` (this command)",
    ],
}

# v0.1.9 dropped these 14 bundled profiles. Their .desktop entries from
# 0.1.7/0.1.8 installs are still on disk under
# ~/.local/share/applications/ — migrate offers (prompts, never auto)
# to remove them so the menu stays clean.
_LEGACY_BUNDLED_SLUGS = (
    "access-o365",
    "calc",
    "cmd",
    "excel-o365",
    "explorer",
    "mspaint",
    "notepad",
    "onenote-o365",
    "outlook-o365",
    "powerpoint-o365",
    "powershell",
    "teams",
    "vscode",
    "word-o365",
)

_VERSION_FILE = "installed_version.txt"
# Pre-tracker installs (0.1.7 and earlier) are assumed to be on this
# version when an existing config is present but no marker file exists.
_PRETRACKER_BASELINE = "0.1.7"


def _apps_registered() -> bool:
    """True if any winpodx app ``.desktop`` entry is installed.

    A non-purge uninstall removes the ``.desktop`` entries but keeps the config,
    so a reinstall can land on the "already current" migrate path with an empty
    app menu. This lets that path detect the empty menu and re-queue discovery.
    Conservative on error (returns True) so a probe failure never forces an
    unnecessary discovery.
    """
    from winpodx.utils.paths import applications_dir

    try:
        return any(applications_dir().glob("winpodx-*.desktop"))
    except OSError:
        return True


def run_migrate(args: argparse.Namespace) -> int:
    """Entry point for ``winpodx migrate``. Returns the process exit code."""
    current = __version__
    installed = _detect_installed_version()

    if installed is None:
        _write_installed_version(current)
        print(
            tr("WinPodX {version}: fresh install recorded. No migration needed.").format(
                version=current
            )
        )
        return 0

    cur_cmp = _version_tuple(current)[:3]
    inst_cmp = _version_tuple(installed)[:3]

    if inst_cmp >= cur_cmp:
        _write_installed_version(current)
        print(tr("WinPodX {version}: already current.").format(version=current))
        # v0.1.9.3: even on "already current" still run the idempotent
        # Windows-side apply. Patch versions (0.1.9.x) collapse to the
        # same (0,1,9) tuple under [:3] truncation, so without this an
        # upgrade from 0.1.9.0 -> 0.1.9.2 would skip the apply entirely
        # — exactly the bug kernalix7 hit. Helpers are idempotent so a
        # no-op run is harmless if everything was already applied.
        non_interactive = bool(getattr(args, "non_interactive", False))
        verbose = bool(getattr(args, "verbose", False))
        # v0.1.9.5: probe for password drift before attempting apply.
        # If FreeRDP auth fails, point the user at `winpodx pod sync-password`
        # rather than letting them watch all three applies fail in confusing
        # ways.
        _probe_password_sync(non_interactive)
        _refresh_compose_for_upgrade()
        status = _apply_runtime_fixes_to_existing_guest(non_interactive, verbose=verbose)
        _maybe_auto_migrate_storage(non_interactive)
        # Repopulate the app menu if it was wiped. A non-purge uninstall removes
        # the .desktop entries but keeps the config, so a reinstall lands here as
        # "already current" and would otherwise never re-run discovery — the GUI
        # then opens to an empty menu / first-run prompt. When nothing is
        # registered, queue discovery (same pending mechanism the cross-version
        # upgrade path uses); the next launch resumes it once the guest is ready.
        # A normal re-run with apps present stays a no-op.
        skip_refresh = bool(getattr(args, "no_refresh", False))
        if non_interactive and not skip_refresh and not _apps_registered():
            from winpodx.utils import pending

            pending.add_step("discovery")
            print(
                tr(
                    "\nApp menu is empty — discovery queued, runs automatically on "
                    "next launch to re-register your Windows apps."
                )
            )
        return status

    print(
        tr("WinPodX: {installed} -> {current} detected\n").format(
            installed=installed, current=current
        )
    )
    _print_whats_new(installed, current)

    non_interactive = bool(getattr(args, "non_interactive", False))
    skip_refresh = bool(getattr(args, "no_refresh", False))
    verbose = bool(getattr(args, "verbose", False))

    # v0.1.8 -> 0.1.9: the 14 bundled .desktop entries are now stale.
    # Offer to clean them up (only when we're crossing the 0.1.9 boundary
    # so we don't keep prompting forever).
    if inst_cmp < (0, 1, 9) <= cur_cmp:
        _maybe_cleanup_legacy_bundled(non_interactive)

    # Always run the idempotent apply chain on a cross-version upgrade.
    # Originally this was gated on `inst_cmp < (0, 1, 9) <= cur_cmp` to
    # back-port OEM v7+v8 fixes to pre-0.1.9 pods, but the chain has
    # since grown (multi_session auto-activate, vbs_launchers, oem_runtime
    # _fixes) and every helper is idempotent — running on a pod that's
    # already at-or-past the relevant fix produces a marker probe + a
    # no-op return, no side effects. Removing the gate ensures users
    # crossing 0.3.0 -> 0.3.x or any future version get newly-added
    # fixes on the existing guest without having to recreate the
    # container.
    _refresh_compose_for_upgrade()
    status = _apply_runtime_fixes_to_existing_guest(non_interactive, verbose=verbose)
    _maybe_auto_migrate_storage(non_interactive)

    if skip_refresh:
        print(tr("\nSkipping app discovery (--no-refresh)."))
    elif non_interactive:
        # An upgrade (install.sh) must auto-apply discovery-dependent changes
        # (file associations, icons, new metadata) without a manual
        # `winpodx app refresh`. Queue discovery as a pending step: the next
        # winpodx launch resumes it automatically (every run calls
        # _maybe_resume_pending on startup) once the guest is ready. No prompt,
        # never blocks the installer.
        from winpodx.utils import pending

        pending.add_step("discovery")
        print(
            tr(
                "\nApp discovery queued — runs automatically on next launch "
                "(applies file associations / icons from this update)."
            )
        )
    elif _prompt_yes(tr("\nRun app discovery now? (scans Windows pod for installed apps)")):
        refresh_status = _attempt_refresh()
        # Readiness failure takes precedence over other errors and deferral.
        status = next(code for code in (4, 1, 5, 0) if code in (status, refresh_status))

    _write_installed_version(current)
    if not status:
        print(tr("\nMigration complete. Marker updated to {version}.").format(version=current))
    print(tr("Re-run this wizard any time with: winpodx migrate"))
    return status


def _maybe_cleanup_legacy_bundled(non_interactive: bool) -> None:
    """Find pre-0.1.9 winpodx-<bundled-slug>.desktop files and offer to remove them.

    Non-interactive mode lists what would be removed but does NOT delete —
    silent destructive ops in automation paths are bad. The user can re-run
    `winpodx migrate` interactively when ready.
    """
    from winpodx.utils.paths import applications_dir, icons_dir

    apps_dir = applications_dir()
    if not apps_dir.exists():
        return

    stale_desktop: list[Path] = []
    for slug in _LEGACY_BUNDLED_SLUGS:
        candidate = apps_dir / f"winpodx-{slug}.desktop"
        if candidate.exists():
            stale_desktop.append(candidate)

    if not stale_desktop:
        return

    print(
        tr(
            "\nFound {count} legacy bundled-app entries from a previous WinPodX version"
            " (these were removed in 0.1.9):"
        ).format(count=len(stale_desktop))
    )
    for d in stale_desktop:
        print(f"  - {d.name}")

    if non_interactive:
        print(
            tr(
                "  (--non-interactive set — skipping cleanup. "
                "Re-run `winpodx migrate` interactively to remove.)"
            )
        )
        return

    if not _prompt_yes(tr("Remove them now?"), default=True):
        print(tr("  Skipped — entries left in place."))
        return

    icon_root = icons_dir()
    removed = 0
    for desktop in stale_desktop:
        try:
            desktop.unlink()
            removed += 1
        except OSError as e:
            print(tr("  warning: could not remove {path}: {error}").format(path=desktop, error=e))
            continue
        # Best-effort matching icon cleanup (won't error if absent).
        for ext_dir in ("scalable/apps", "32x32/apps"):
            for ext in ("svg", "png"):
                icon_file = icon_root / ext_dir / f"{desktop.stem}.{ext}"
                try:
                    icon_file.unlink()
                except OSError:
                    pass
    print(
        tr("  Removed {removed} of {total} legacy entries.").format(
            removed=removed, total=len(stale_desktop)
        )
    )


def _detect_installed_version() -> Optional[str]:
    """Return the recorded installed version, 'pre-tracker baseline', or None.

    Priority:
    1. ``installed_version.txt`` if readable.
    2. If ``winpodx.toml`` exists (pre-tracker upgrade), return the
       baseline (``0.1.7``).
    3. Otherwise return ``None`` — treated as a fresh install.
    """
    marker = _read_installed_version()
    if marker:
        return marker
    from winpodx.core.config import Config

    if Config.path().exists():
        return _PRETRACKER_BASELINE
    return None


def _read_installed_version() -> Optional[str]:
    """Return the version string from the marker file, or None if absent/invalid.

    Reads at most ``_MAX_MARKER_BYTES`` and requires the stripped content
    to match ``_MARKER_VERSION_RE``. An oversized or malformed marker is
    treated as absent so the caller falls through to the pre-tracker
    baseline path; a warning is emitted to stderr so the user can clean
    up the file.
    """
    path = config_dir() / _VERSION_FILE
    try:
        with path.open("rb") as fh:
            raw = fh.read(_MAX_MARKER_BYTES + 1)
    except (FileNotFoundError, OSError):
        return None

    if len(raw) > _MAX_MARKER_BYTES:
        print(
            f"warning: {path} exceeds {_MAX_MARKER_BYTES} bytes; ignoring marker.",
            file=sys.stderr,
        )
        return None

    try:
        content = raw.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        print(f"warning: {path} is not valid UTF-8; ignoring marker.", file=sys.stderr)
        return None

    if not content:
        return None
    if not _MARKER_VERSION_RE.fullmatch(content):
        print(
            f"warning: {path} content {content!r} is not a valid version; ignoring marker.",
            file=sys.stderr,
        )
        return None
    return content


HostVersionState = Literal["outdated", "current", "unknown"]


@dataclass(frozen=True, slots=True)
class HostVersionStatus:
    state: HostVersionState
    installed_version: Optional[str]


def _read_installed_version_quiet() -> Optional[str]:
    path = config_dir() / _VERSION_FILE
    try:
        with path.open("rb") as fh:
            raw = fh.read(_MAX_MARKER_BYTES + 1)
    except (FileNotFoundError, OSError):
        return None

    if len(raw) > _MAX_MARKER_BYTES:
        return None

    try:
        content = raw.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        return None

    if not content or not _MARKER_VERSION_RE.fullmatch(content):
        return None
    return content


def get_host_version_status(package_version: str) -> HostVersionStatus:
    """Compare the host marker against ``package_version`` (read-only).

    Never writes the marker and never invokes migration. Numeric tuples
    are zero-padded to equal width before comparison so trailing segment
    differences (patch, fourth segment) compare correctly; pre-release
    suffixes share their leading digits and therefore compare equal.
    """
    installed = _read_installed_version_quiet()
    if installed is None:
        return HostVersionStatus(state="unknown", installed_version=None)

    installed_t = _version_tuple(installed)
    package_t = _version_tuple(package_version)
    width = max(len(installed_t), len(package_t))
    padded_installed = installed_t + (0,) * (width - len(installed_t))
    padded_package = package_t + (0,) * (width - len(package_t))
    state: HostVersionState = "outdated" if padded_installed < padded_package else "current"
    return HostVersionStatus(state=state, installed_version=installed)


def _write_installed_version(version: str) -> None:
    """Write ``version`` to the marker file, 0644 permissions."""
    path = config_dir() / _VERSION_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(version + "\n", encoding="utf-8")
    try:
        path.chmod(0o644)
    except OSError:
        # Non-fatal; file already exists on POSIX with umask defaults.
        pass


def _version_tuple(v: str) -> tuple[int, ...]:
    """Parse ``'0.1.8'`` -> ``(0, 1, 8)``.

    Extracts leading digits from each dot-segment so pre-release
    suffixes (``0.1.8rc1``, ``0.3.0-RTM1``, ``0.3.0+dev``) parse to a
    full N-tuple that compares correctly against shipped tuples.
    Without this, ``0.3.0-RTM1`` split on '.' would yield
    ``['0', '3', '0-RTM1']``; the old loop hit ``int('0-RTM1')`` which
    raised, broke out, and returned ``(0, 3)`` — a 2-tuple that lex-
    compared < every ``(0, 3, 0)`` shipped, dropping migrate's
    apply-fixes step on the floor for every RTM-suffixed install.
    """
    out: list[int] = []
    for segment in v.strip().split("."):
        m = re.match(r"^(\d+)", segment)
        if not m:
            break
        out.append(int(m.group(1)))
        if not segment.isdigit():
            # Mixed segment (leading digits + pre-release tag) —
            # extracted the digits, now stop. The remaining tag is a
            # pre-release marker that doesn't carry comparable order
            # for our [:3] comparison purposes.
            break
    return tuple(out)


def _print_whats_new(installed: str, current: str) -> None:
    """Print per-version notes for every version in ``(installed, current]``."""
    inst = _version_tuple(installed)[:3]
    cur = _version_tuple(current)[:3]

    relevant: list[tuple[tuple[int, ...], str, list[str]]] = []
    for ver, notes in _VERSION_NOTES.items():
        v = _version_tuple(ver)[:3]
        if inst < v <= cur:
            relevant.append((v, ver, notes))
    relevant.sort()

    if not relevant:
        print(tr("(No user-facing release notes for the versions between installed and current.)"))
        return

    for _, ver, notes in relevant:
        print(tr("What's new in {ver}:").format(ver=ver))
        for note in notes:
            print(f"  - {note}")
        print()


def _prompt_yes(question: str, default: bool = True) -> bool:
    """Interactive yes/no prompt. Returns True on accept, False on decline/EOF.

    Empty input returns ``default``.
    """
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        response = input(f"{question} {suffix}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not response:
        return default
    return response in ("y", "yes")


def _probe_password_sync(non_interactive: bool) -> None:
    """v0.1.9.5: detect cfg/Windows password drift before apply.

    Fires a tiny no-op PS payload through the FreeRDP RemoteApp channel.
    If the channel returns a parseable result, auth worked and the
    password is in sync. If it raises a "no result file" or auth-flavored
    error, we know cfg.password no longer matches Windows. In that case
    we surface the recovery instructions and let the apply fall through
    naturally (it will fail the same way and the user has the context).
    """
    try:
        from winpodx.core.config import Config
        from winpodx.core.pod import PodState, pod_status
        from winpodx.core.transport import TransportError, dispatch
        from winpodx.core.windows_exec import WindowsExecError, run_in_windows
    except ImportError as e:
        print(f"  (skipping password-sync probe: {e})")
        return

    cfg = Config.load()
    if cfg.pod.backend not in ("podman", "docker"):
        return
    try:
        if pod_status(cfg).state != PodState.RUNNING:
            return
    except Exception:  # noqa: BLE001
        return

    # v0.4.0 (post-rc1): install.sh exports WINPODX_REQUIRE_AGENT=1 while
    # install.bat may still be running in the autologon User session. In that
    # window this probe must NEVER open a FreeRDP session: a single RDP login
    # can kick the autologon session before rdprrap is active, killing
    # install.bat mid-stage. So in require-agent mode we either probe through
    # AgentTransport directly or defer; do not call wait_for_windows_responsive
    # (it can return True with only RDP up) and do not use dispatch() (it can
    # fall back to FreeRDP).
    import os

    if os.environ.get("WINPODX_REQUIRE_AGENT") == "1":
        from winpodx.core.transport.agent import AgentTransport

        print("\nProbing Windows-side authentication...")
        agent = AgentTransport(cfg)
        status = agent.health()
        if not status.available:
            print(
                "  (probe deferred — agent /health not up yet, "
                "skipping FreeRDP fallback to avoid kicking install.bat's "
                "autologon session; password drift will be re-checked on "
                "the next `winpodx migrate` once the agent comes up)"
            )
            return
        try:
            agent.exec(
                "Write-Output 'sync-check'",
                timeout=60,
                description="probe-password-sync",
            )
        except TransportError as e:
            print(f"  (probe inconclusive: {e})")
            return
        print("  Password sync OK.")
        return

    # v0.2.0.4: gate the probe on wait_for_windows_responsive. Without
    # this, a fresh --purge install (where Windows VM inside QEMU is
    # still booting in the background) makes the probe fire too early,
    # FreeRDP returns rc=147 ERRCONNECT_CONNECT_TRANSPORT_FAILED with a
    # "no result file written" wrapper message, the matcher saw "no
    # result file" and falsely classified it as auth failure → surfaced
    # a bogus "cfg.password does not match Windows" warning on every
    # fresh install. The probe only makes sense when we can actually
    # reach the guest; if not, skip silently and let the apply step
    # (which has its own wait gate) decide.
    from winpodx.core.provisioner import wait_for_windows_responsive

    print("\nProbing Windows-side authentication...")
    if not wait_for_windows_responsive(cfg, timeout=600):
        print("  (probe deferred — guest still booting; will retry on next ensure_ready)")
        return

    # Prefer the v0.3.0 agent transport — its /exec runs the script via
    # CreateNoWindow=$true so no PowerShell window flashes for the user.
    # FreeRDP RemoteApp stays as fallback, but the user-visible flash on
    # GUI startup that 0.3.0 RTM users reported on 2026-05-01 was this
    # probe firing through the legacy channel during pending.resume().
    def _probe_once() -> None:
        try:
            transport = dispatch(cfg)
        except Exception:  # noqa: BLE001 — degrade silently to FreeRDP
            transport = None
        if transport is not None and transport.name == "agent":
            try:
                transport.exec(
                    "Write-Output 'sync-check'",
                    timeout=60,
                    description="probe-password-sync",
                )
            except TransportError as exc:
                raise WindowsExecError(str(exc)) from exc
            return
        # FreeRDP handshake + RemoteApp launch + tsclient redirection
        # negotiation can take 30+ seconds on first contact after a cold
        # pod start. 20s was too aggressive and surfaced as
        # "(probe inconclusive: ... timed out after 20s)".
        run_in_windows(
            cfg,
            "Write-Output 'sync-check'",
            description="probe-password-sync",
            timeout=60,
        )

    try:
        _probe_once()
        return
    except WindowsExecError as e:
        msg = str(e).lower()
        # v0.2.0.4: tighten error classification. Transport-level
        # failures (rc=131 activation timeout, rc=147 connection reset,
        # "transport_failed", etc.) mean the guest isn't ready — they
        # do NOT mean the password is wrong. Only treat "auth"-flavored
        # FreeRDP errors as drift indicators.
        is_transport_error = (
            "rc=131" in msg
            or "rc=147" in msg
            or "errconnect_connect_transport_failed" in msg
            or "errconnect_activation_timeout" in msg
            or "transport_read_layer" in msg
            or "connection reset" in msg
            or "transport failed" in msg
        )
        is_auth_error = (
            "auth" in msg
            or "logon_failure" in msg
            or "errconnect_logon" in msg
            or "0xc000006d" in msg  # STATUS_LOGON_FAILURE
        )
        if is_auth_error and not is_transport_error:
            print(
                "  WARNING: cfg.password does not match Windows guest's account "
                "password (FreeRDP authentication failed).\n"
                "  This usually means password rotation has been silently failing "
                "for prior WinPodX versions (the runtime apply path was broken).\n"
                "\n"
                "  To fix: run `winpodx pod sync-password` and provide the "
                "password Windows currently accepts (typically the original "
                "from your initial setup). The Windows-side apply step below "
                "will fail until you do this."
            )
        else:
            print(f"  (probe inconclusive: {e})")
    else:
        print("  Password sync OK.")


def _refresh_compose_for_upgrade() -> None:
    from winpodx.core.config import Config

    cfg = Config.load()
    if cfg.pod.backend not in ("podman", "docker"):
        return  # the manual backend doesn't use the dockur image / compose

    # Always regenerate compose.yaml on upgrade. Compose-template features that
    # land in a release (e.g. live-USB infra #286 or bare-metal disguise #246's
    # CPU_FLAGS / -smbios) must reach an existing guest too. Snapshot the old
    # rendering first so we can tell whether anything actually changed.
    from winpodx.utils.paths import config_dir

    compose_path = config_dir() / "compose.yaml"
    try:
        old_compose = compose_path.read_text(encoding="utf-8") if compose_path.exists() else ""
    except OSError:
        old_compose = ""
    try:
        from winpodx.core.compose import generate_compose

        generate_compose(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"  warning: compose.yaml regenerate failed ({e})")
        return
    try:
        new_compose = compose_path.read_text(encoding="utf-8") if compose_path.exists() else ""
    except OSError:
        new_compose = ""

    if new_compose == old_compose:
        return  # nothing changed — no recreate, no noise

    # compose.yaml changed because a compose-template feature changed. The
    # container keeps its OLD spec/QEMU command line until it is recreated, so
    # an update that changed compose must recreate to actually apply it — even
    # if the pod is currently stopped. Deferring the stopped case to "next pod
    # start" used to strand the user: e.g. a prior start that failed on a
    # since-fixed compose left the pod down, and the next update regenerated
    # compose but didn't recreate, so they had to run `winpodx pod recreate` by
    # hand. Recreate unconditionally here; migrate only runs on an
    # already-set-up install, so a container exists (stop_pod is a no-op if
    # already stopped, start_pod brings it up on the new compose). Storage
    # volume is preserved — no ISO redownload, no Sysprep, ~30 s.
    from winpodx.core.pod import start_pod, stop_pod

    print(
        "  compose.yaml changed — recreating the container to apply it now\n"
        "  (~30 s, storage volume preserved — no ISO redownload, no Sysprep)..."
    )
    try:
        stop_pod(cfg)
        start_pod(cfg)
    except Exception as e:  # noqa: BLE001 — never let this abort migrate
        print(f"  warning: recreate failed ({e}); applies on next `winpodx pod start`.")


def _apply_runtime_fixes_to_existing_guest(non_interactive: bool, *, verbose: bool = False) -> int:
    """v0.1.9.2: push OEM v7+v8 equivalents to the guest without recreating it.

    install.bat only runs on dockur's first-boot unattended path — existing
    containers from 0.1.6 / 0.1.7 / 0.1.8 / 0.1.9 / 0.1.9.1 never picked up
    NIC-power, TermService-failure, max_sessions, or RDP-timeout fixes
    shipped in later versions. We pipe the equivalent PowerShell to the
    running guest via the same `podman exec` channel discovery uses.

    Return the provisioning exit status for an unready guest or deferred agent
    or discovery so the installer can preserve pending setup rather than clear it.
    """
    print("\nApplying Windows-side fixes to your existing pod...")
    try:
        from winpodx.core.config import Config
        from winpodx.core.pod import PodState, pod_status
        from winpodx.core.pod.disguise import DisguiseImageError
        from winpodx.core.provisioner import (
            ProvisionAgentUnavailable,
            ProvisionError,
            ensure_ready,
            finish_provisioning,
        )
    except ImportError as e:
        print(f"  warning: cannot load provisioner helpers ({e}); skipping.")
        return 1

    cfg = Config.load()
    if cfg.pod.backend not in ("podman", "docker"):
        print(f"  Skipped: backend {cfg.pod.backend!r} doesn't support runtime apply.")
        return 0

    try:
        state = pod_status(cfg).state
    except Exception as e:  # noqa: BLE001
        print(f"  warning: cannot probe pod state ({e}); skipping runtime apply.")
        return 1

    if state != PodState.RUNNING:
        print(f"  Pod is {state.value if hasattr(state, 'value') else state}, not running.")
        # An update must leave the pod updated AND running: deferring to "next
        # launch" stranded guest-side changes (the new guest_share, fixes) and
        # left users confused that the update "did nothing". Start the pod and
        # apply now. Non-interactive (install.sh) does it unprompted; the
        # existing install means no ISO/Sysprep — a ~30-90 s reused boot. The
        # interactive path keeps the confirm so a manual `winpodx migrate`
        # doesn't boot Windows unexpectedly.
        if not non_interactive and not _prompt_yes("  Start the pod now and apply?", default=True):
            print("  Skipped — apply will run automatically next time the pod starts.")
            return 0
        print("  Starting the pod to apply the update (existing install — no ISO/Sysprep)...")
        try:
            ensure_ready(cfg)
        except (ProvisionError, DisguiseImageError) as e:
            print(f"  warning: pod start failed ({e}). Try `winpodx pod start --wait`.")
            return 4
        except Exception as e:  # noqa: BLE001 — keep host setup errors distinct from readiness
            print(f"  {tr('Error')}: {e}")
            return 1

    # 0.6.0 item B: delegate the wait-ready → agent-gate → apply-fixes →
    # discovery chain to the single source of truth
    # ``core.provisioner.finish_provisioning``. The migrate-specific gating
    # the old inline code carried is preserved via parameters:
    #
    #   * require_agent=True — the hard agent gate. Every apply helper goes
    #     through dispatch(cfg), which prefers AgentTransport (HTTP to
    #     127.0.0.1:8765) and silently falls back to FreerdpTransport when
    #     /health doesn't answer. On a freshly-booted pod rdprrap multi-
    #     session is NOT yet active (install.bat is still mid-script cycling
    #     TermService), so a new FreeRDP login would KICK the autologon
    #     session install.bat runs in and kill the install mid-stage
    #     (kernalix7's 2026-05-02..04 smoke failures). require_agent=True
    #     makes finish_provisioning raise ProvisionAgentUnavailable rather
    #     than race FreeRDP; we catch it and skip with the same "deferred
    #     until next launch" guidance the old gate printed. The apply chain
    #     is purely additive on a fresh install (OEM v22+ already applied
    #     everything), so skipping is strictly safer than racing.
    #
    #   * with_discovery=True, retries=5 — migrate now folds discovery into
    #     the chain (previously a separate interactive prompt). retries=5
    #     rather than install.sh's 6× because migrate runs against an
    #     already-settled agent more often than not.
    #
    #   * with_reverse_open=cfg.reverse_open.enabled — 0.6.0 item B follow-up:
    #     install.sh's upgrade path is now just `winpodx migrate` (it no longer
    #     runs a separate host-open step), so migrate has to carry reverse-open
    #     too or upgrades would stop re-pushing the manifest after guest_sync
    #     refreshed the guest scripts. Idempotent (re-push), so doing it on an
    #     interactive `winpodx migrate` as well is harmless / more correct.
    def _rich_wait(_cfg, timeout: int) -> bool:
        # Upgrade path shows the same live boot progress fresh installs get
        # (pre-0.6.0 install.sh ran `pod wait-ready --logs` for BOTH fresh and
        # upgrade before splitting into migrate/discovery). ``verbose`` mirrors
        # the user's `winpodx migrate --verbose` (or `install.sh --verbose` on
        # an upgrade): off = the clean self-erasing line; on = raw container
        # firehose. Injected to keep core/provisioner cli-free.
        from winpodx.cli.pod import _wait_ready

        try:
            _wait_ready(timeout, show_logs=True, verbose=verbose)
            return True
        except SystemExit as exc:
            return exc.code in (0, None)

    print("  Waiting for Windows guest to finish booting + applying fixes...")
    try:
        results = finish_provisioning(
            cfg,
            wait_timeout=600,
            require_agent=True,
            with_reverse_open=getattr(cfg.reverse_open, "enabled", False),
            with_discovery=True,
            respawn_agent=False,
            retries=5,
            wait_fn=_rich_wait,
        )
    except ProvisionAgentUnavailable:
        print(
            "  Agent not yet up (still on FreeRDP-only channel).\n"
            "  Skipping runtime apply to avoid kicking the autologon\n"
            "  RDP session that install.bat runs in. The OEM bundle on\n"
            "  freshly-created pods already applies the same registry /\n"
            "  service state at first boot, so this is a no-op for fresh\n"
            "  installs. For an existing pod that needs apply-chain to\n"
            "  catch up, run `winpodx pod apply-fixes` once the agent is\n"
            "  up (typically 1-2 minutes after first boot completes)."
        )
        return 5

    if results.get("wait_ready") == "timeout":
        print(
            "  Windows guest still booting — skipping runtime apply.\n"
            "  Run `winpodx pod apply-fixes` once `winpodx pod status` reports "
            "the pod is fully up, or just launch any app and the apply will "
            "fire automatically."
        )
        return 4

    apply_results = results.get("apply_fixes", {})
    failures: list[str] = [
        f"{name}: {status}" for name, status in apply_results.items() if status != "ok"
    ]

    if failures:
        print("  warning: some applies failed (others may have succeeded):")
        for f in failures:
            print(f"    - {f}")
        print(
            "  Re-run `winpodx migrate` after fixing the underlying issue, "
            "or recreate the container as a last resort."
        )
    else:
        print(
            "  OK: applied to existing guest (no container recreate needed). "
            "RDP timeouts / NIC power-save / TermService recovery now active."
        )

    # Push the refreshed guest *scripts* (agent.ps1, rdprrap, shim, urlacl)
    # when the host has been upgraded past the guest's version stamp. The
    # apply chain above only re-runs the idempotent registry/runtime fixes;
    # it does NOT redeliver /oem. Triggering the autosync here makes a single
    # `winpodx migrate` the complete migration for package / AppImage / flatpak
    # users (whose upgrade path never runs install.sh): host version stamp +
    # storage + registry fixes + guest scripts. No-op when the guest already
    # matches the host (stamp equal) or guest_autosync is off; the same sync
    # also fires on the next `pod start`, so this is best-effort.
    try:
        from winpodx.core.guest_sync import maybe_autosync

        if maybe_autosync(cfg):
            print("  Guest scripts synced to the upgraded host (agent restarted).")
    except Exception as e:  # noqa: BLE001
        print(f"  note: guest script sync deferred to next pod start ({e}).")

    if failures:
        return 1
    discovery = results.get("discovery")
    return 5 if isinstance(discovery, str) and discovery.startswith("failed:") else 0


def _maybe_auto_migrate_storage(non_interactive: bool) -> None:
    """Auto-migrate `winpodx-data` named volume to a NoCoW bind mount on btrfs.

    Hook: runs at the tail of `winpodx migrate`, after the apply chain
    has settled the existing guest. Conditions for triggering:

    - cfg.pod.backend in {podman, docker}
    - cfg.pod.storage_path is empty (= legacy named-volume mode, hasn't
      been migrated yet)
    - the `winpodx-data` named volume actually exists
    - its mountpoint is on btrfs

    When all four hold, we run the same migration path as
    `winpodx setup --migrate-storage` (stop pod → chattr +C empty
    target → rsync → persist storage_path → remove old volume →
    restart). Interactive runs prompt for confirmation (default Yes);
    non-interactive runs (install.sh post-upgrade) auto-execute, since
    the user is already on btrfs in a degraded state and the whole
    point of running migrate is to apply fixes.

    Best-effort: any failure leaves the named volume intact (the
    migration code preserves the source until copy succeeds), so
    interrupted migrations don't lose Windows.
    """
    try:
        from winpodx.core.config import Config
        from winpodx.core.storage_migration import (
            default_target_path,
            execute_migration,
            get_volume_mountpoint,
            named_volume_exists,
            plan_migration,
        )
        from winpodx.utils.btrfs import detect_path_fs
    except ImportError:
        return  # storage_migration not available in this build

    cfg = Config.load()
    if cfg.pod.backend not in ("podman", "docker"):
        return
    if cfg.pod.storage_path:
        return  # already on bind mount

    # Defence-in-depth: refuse to auto-migrate when the default bind-mount
    # target already has data. kernalix7 hit a confusing reproducer on
    # 2026-05-06 where install.sh ran twice in close succession and the
    # second run found the volume `winpodx_winpodx-data` recreated by
    # `podman-compose up` while `cfg.pod.storage_path` had reverted to
    # empty (still investigating root cause — could be a stale install
    # dir loading the OLD `PodConfig` dataclass that lacked the field).
    # The auto-migration then ran a SECOND rsync of 64 GiB into the
    # already-populated bind mount, silently overwriting the first
    # migration's `data.img` (which had `chattr +C` applied via the
    # manual recovery cp) with a fresh CoW-fragmented copy. Whatever
    # cleared `storage_path`, the bind-mount data on disk is the
    # source of truth: if `~/.local/share/winpodx/storage` is non-empty,
    # the migration has already run at least once and re-running would
    # be destructive. We bail out and instruct the user to either
    # restore `storage_path` in `winpodx.toml` or move the populated
    # directory aside before retrying.
    target = default_target_path()
    if target.exists() and any(target.iterdir()):
        print()
        print(
            f"NOTE: skipping auto storage-migration — target {target} is not empty.\n"
            f"  This usually means the migration already completed on a previous\n"
            f"  install but cfg.pod.storage_path is empty in winpodx.toml. To use\n"
            f"  the existing bind mount, set:\n"
            f'    storage_path = "{target}"\n'
            f"  in [pod] of ~/.config/winpodx/winpodx.toml. Or, to start fresh,\n"
            f"  move {target} aside and re-run `winpodx setup --migrate-storage`."
        )
        return

    if not named_volume_exists(cfg.pod.backend):
        return
    mp = get_volume_mountpoint(cfg.pod.backend)
    if mp is None:
        return
    if detect_path_fs(mp) != "btrfs":
        return  # not on btrfs, no benefit

    print()
    print(tr("Detected: legacy 'winpodx-data' volume on btrfs."))
    print(tr("  btrfs Copy-on-Write fragments the Windows raw disk image and"))
    print(tr("  slows pod recreates. Auto-migrating to a per-user bind mount"))
    print(tr("  with NoCoW so the Windows install becomes 5-10× faster to boot."))

    plan_or_err = plan_migration(cfg)
    if isinstance(plan_or_err, str):
        print(tr("  Skipping migration: {detail}").format(detail=plan_or_err))
        print(tr("  Manual retry: winpodx setup --migrate-storage"))
        return

    plan = plan_or_err
    size_gib = plan.source_size_bytes // (1 << 30)
    print(
        f"  Source: {plan.source_mountpoint} ({size_gib} GiB)\n"
        f"  Target: {plan.target_path}\n"
        f"  Cost:   one-time rsync, ~5-10 min on NVMe; pod stopped during copy."
    )

    if not non_interactive:
        if not _prompt_yes(tr("\n  Migrate now?"), default=True):
            print(tr("  Skipped — re-run later with: winpodx setup --migrate-storage"))
            return
    else:
        print(tr("  Running automatically (non-interactive mode)..."))

    print(tr("\nMigrating storage..."))
    result = execute_migration(cfg, plan, start_pod=True)
    if result.status == "ok":
        print(tr("  OK: {detail}").format(detail=result.detail))
        print(tr("  Future pod recreates will be NoCoW (5-10× faster on btrfs)."))
    else:
        print(tr("  FAIL: {detail}").format(detail=result.detail))
        print(tr("  The original named volume is preserved; you can retry with:"))
        print(tr("    winpodx setup --migrate-storage"))


def _attempt_refresh() -> int:
    """Run discovery, returning its provisioning status."""
    from winpodx.core.config import Config

    cfg = Config.load()

    try:
        from winpodx.core.discovery import (
            DiscoveryError,
            discover_apps,
            persist_discovered,
        )
        from winpodx.core.pod.disguise import DisguiseImageError
        from winpodx.core.provisioner import (
            ProvisionError,
            ensure_ready,
            wait_for_windows_responsive,
        )
    except ImportError:
        print(tr("\n  Discovery unavailable in this build. Skipping."))
        return 1

    if not _pod_is_running(cfg):
        if not _prompt_yes(
            tr("  Pod is not running. Start it first? (first boot can take ~1 minute)")
        ):
            print(
                tr("\n  Skipping refresh. Later: `winpodx pod start --wait && winpodx app refresh`")
            )
            return 0
        try:
            print(tr("\n  Starting pod..."))
            ensure_ready(cfg)
        except (ProvisionError, DisguiseImageError) as exc:
            print(tr("\n  Could not start pod: {error}").format(error=exc))
            print(tr("  Run `winpodx pod start --wait` manually and try again."))
            return 4
        except Exception as exc:  # noqa: BLE001 — keep host setup errors distinct from readiness
            print(f"  {tr('Error')}: {exc}")
            return 1

    # v0.2.0.3: discovery hits the same FreeRDP RemoteApp channel as the
    # apply path, so it suffers the same race when Windows VM inside QEMU
    # is still booting. Wait until the guest is responsive (or skip with
    # a useful message) before running the scan; otherwise the user just
    # sees rc=147 connection-reset right after a fresh install.
    print(tr("\n  Waiting for Windows guest to be ready (up to 180s)..."))
    if not wait_for_windows_responsive(cfg, timeout=600):
        print(
            tr(
                "  Windows guest still booting — skipping discovery for now.\n"
                "  Re-run later with: winpodx app refresh"
            )
        )
        return 4

    # v0.4.0 (post-rc1): retry up to 3 times with 10s spacing.
    # `_apply_vbs_launchers` (which runs as part of the apply chain just
    # before this prompt) ends by spawning agent-respawn.ps1 detached.
    # The respawn waits ~3s, kills the running agent, then starts a new
    # one. If the user accepts the discovery prompt fast enough, the
    # /exec hits the agent during that kill-then-restart window and gets
    # "Remote end closed connection without response". Three attempts at
    # 10s spacing covers the respawn cycle plus any HKCU\Run-driven
    # restart race; final failure still prints the retry-later hint so
    # the user knows pending-resume isn't silently kicking in here.
    print(tr("\n  Scanning Windows pod for installed apps..."))
    last_exc: DiscoveryError | None = None
    for attempt in (1, 2, 3, 4, 5, 6):
        try:
            apps = discover_apps(cfg)
            written = persist_discovered(apps)
            print(
                tr("  Discovered {count} app(s); wrote {written} profile(s).").format(
                    count=len(apps), written=len(written)
                )
            )
            return 0
        except DiscoveryError as exc:
            last_exc = exc
            if attempt < 6:
                print(
                    tr(
                        "  attempt {attempt} deferred ({error}); retrying in 10s"
                        " (agent may be respawning)..."
                    ).format(attempt=attempt, error=exc)
                )
                import time as _time

                _time.sleep(10)
    print(tr("\n  Discovery failed: {error}").format(error=last_exc))
    print(tr("  Retry later with: winpodx app refresh"))
    return 5


def _pod_is_running(cfg) -> bool:
    """Lightweight ``{runtime} ps --filter name=...`` check.

    Returns ``False`` for the manual backend — it doesn't support
    discovery yet (v0.2.0 guest-agent work), so migrate just surfaces
    whatever error ``core.discovery`` emits when called.
    """
    runtime = cfg.pod.backend
    if runtime not in ("podman", "docker"):
        return False
    try:
        result = subprocess.run(  # noqa: S603 — args is a fixed list
            [
                runtime,
                "ps",
                "--filter",
                f"name={cfg.pod.container_name}",
                "--format",
                "{{.State}}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            env=runtime_env(cfg),
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return False
    return "running" in result.stdout.lower()
