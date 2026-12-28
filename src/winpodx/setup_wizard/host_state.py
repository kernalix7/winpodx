# SPDX-License-Identifier: MIT
"""Read-only detection of host-side state that pkexec apply will fix."""

from __future__ import annotations

import errno
import fcntl
import grp
import os
import pwd
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from winpodx.core.i18n import tr

if TYPE_CHECKING:
    from winpodx.core.config import Config
    from winpodx.utils.deps import DepCheck


@dataclass(frozen=True, slots=True)
class PreflightIssue:
    """A host prerequisite finding and its actionable detail."""

    key: str
    detail: str  # Localized by the producer; may include raw diagnostic output.
    fixable: bool

    def message(self) -> str:
        action = tr("Fixable") if self.fixable else tr("Manual action")
        return tr("{action}: {detail}").format(action=action, detail=self.detail)


@dataclass(frozen=True, slots=True)
class PreflightReport:
    failures: tuple[PreflightIssue, ...]
    warnings: tuple[PreflightIssue, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.failures

    def message(self) -> str:
        details = "\n".join("- " + issue.message() for issue in self.failures)
        return tr("Host preflight failed:") + "\n" + details


@dataclass(frozen=True, slots=True)
class PreflightFacts:
    host: HostState
    cpu_virtualization: bool
    ram_gib: float
    disk_free_gb: float
    disk_required_gb: float
    iso_required_gb: float
    backend: str
    deps: dict[str, DepCheck]
    compose_available: bool
    rootless: bool
    vm_ram_gb: int = 0


def assess_host_ram(ram_gib: float, vm_ram_gb: int) -> PreflightReport:
    """Assess the RAM prerequisites shared by setup and pod startup."""
    # Linux reports usable RAM after kernel and hardware reservations:
    # https://docs.kernel.org/filesystems/proc.html#meminfo
    # Allow up to 1 GiB of reservations on an 8 GB host (#952).
    if ram_gib < 7:
        return PreflightReport(
            (
                PreflightIssue(
                    "ram",
                    tr(
                        "At least 8 GB of installed host RAM is required "
                        "(found {ram_gib:.1f} GiB usable)."
                    ).format(ram_gib=ram_gib),
                    False,
                ),
            )
        )
    if ram_gib < vm_ram_gb + 2:
        return PreflightReport(
            (),
            warnings=(
                PreflightIssue(
                    "ram",
                    tr(
                        "The selected VM leaves little RAM for Linux "
                        "({vm_ram_gb} GiB assigned, {ram_gib:.1f} GiB usable on the host). "
                        "Windows or Linux may slow down."
                    ).format(vm_ram_gb=vm_ram_gb, ram_gib=ram_gib),
                    False,
                ),
            ),
        )
    return PreflightReport(())


def inspect_ram_preflight(cfg: Config) -> PreflightReport:
    """Check only the local RAM policy, leaving remote guests unaffected."""
    if cfg.pod.backend not in ("podman", "docker"):
        return PreflightReport(())

    return assess_host_ram(_host_ram_gib_for(cfg), cfg.pod.ram_gb)


def _host_ram_gib_for(cfg: Config) -> float:
    """``MemTotal`` of the machine the VM runs on: the pod host for a remote pod."""
    from winpodx.core.pod import remote
    from winpodx.utils.specs import detect_host_ram_gib

    if not remote.is_remote(cfg):
        return detect_host_ram_gib()
    snapshot = remote.facts(cfg)
    return snapshot.mem_total_gb if snapshot is not None else float("inf")


def _host_state_for(cfg: Config) -> HostState:
    """HostState of the machine the container runs on.

    For a remote pod the device facts come from the ssh probe. Group and
    subid facts can't be checked there without a shell as that user's
    login, and are moot once ``/dev/kvm`` is readable and rootless podman
    already answers (the backend check covers the latter) -- so they are
    reported as satisfied rather than guessed at.
    """
    from winpodx.core.pod import remote

    if not remote.is_remote(cfg):
        return detect_host_state()
    snapshot = remote.facts(cfg)
    if snapshot is None:
        return HostState(
            in_kvm_group=False,
            kvm_group_exists=False,
            dev_kvm_present=False,
            dev_kvm_readable=False,
            subuid_configured=False,
            subgid_configured=False,
            kvm_module_persistent=False,
        )
    return HostState(
        in_kvm_group=snapshot.dev_kvm_readable,
        kvm_group_exists=True,
        dev_kvm_present=snapshot.dev_kvm_present,
        dev_kvm_readable=snapshot.dev_kvm_readable,
        subuid_configured=True,
        subgid_configured=True,
        kvm_module_persistent=snapshot.dev_kvm_present,
    )


def _cpu_virtualization_for(cfg: Config) -> bool:
    from winpodx.core.pod import remote

    if not remote.is_remote(cfg):
        return _cpu_virtualization_available()
    snapshot = remote.facts(cfg)
    return snapshot.virtualization if snapshot is not None else False


def assess_preflight(facts: PreflightFacts) -> PreflightReport:
    """Assess independent host requirements together, without changing the host."""
    issues: list[PreflightIssue] = []
    warnings: tuple[PreflightIssue, ...] = ()

    def add(key: str, detail: str, fixable: bool = False) -> None:
        issues.append(PreflightIssue(key, detail, fixable))

    if facts.backend in ("podman", "docker"):
        if not facts.cpu_virtualization:
            add(
                "cpu_virtualization",
                tr("Enable CPU virtualization (VT-x / AMD-V) in firmware."),
            )
        if not facts.host.dev_kvm_present:
            add(
                "dev_kvm_present",
                tr("Load the KVM module; check virtualization in firmware."),
            )
        elif not facts.host.kvm_access_ok:
            detail = (
                tr("KVM device check failed: {error}. Check the KVM device or passthrough.").format(
                    error=facts.host.dev_kvm_error
                )
                if facts.host.dev_kvm_error
                else tr("Grant this user read/write access to /dev/kvm (kvm group or udev rules).")
            )
            add("dev_kvm_readable", detail, facts.host.kvm_group_fixable)
        ram_report = assess_host_ram(facts.ram_gib, facts.vm_ram_gb)
        issues.extend(ram_report.failures)
        warnings = ram_report.warnings
        needed = facts.disk_required_gb + facts.iso_required_gb
        if facts.disk_free_gb < needed:
            add(
                "disk",
                tr("Free {needed:g} GiB on Windows storage (available {available:g} GiB).").format(
                    needed=needed, available=facts.disk_free_gb
                ),
            )
        if facts.backend == "podman" and facts.rootless:
            if not facts.host.subuid_configured:
                add("subuid_configured", tr("Configure /etc/subuid for rootless Podman."), True)
            if not facts.host.subgid_configured:
                add("subgid_configured", tr("Configure /etc/subgid for rootless Podman."), True)
        backend = facts.deps.get(facts.backend)
        if backend is None or not backend.found:
            add(
                "backend",
                tr("Install the {backend} container backend.").format(backend=facts.backend),
            )
        elif backend.daemon_reachable is False:
            add(
                "backend",
                backend.note
                or tr("{backend} is not usable; check its daemon.").format(backend=facts.backend),
            )
        if not facts.compose_available:
            add(
                "compose",
                tr("Install a usable {backend} compose provider.").format(backend=facts.backend),
            )
    if not facts.deps["freerdp"].found:
        add("freerdp", tr("Install FreeRDP 3+ before running Windows apps."))
    return PreflightReport(tuple(issues), warnings)


def _cpu_virtualization_available() -> bool:
    if os.uname().machine in ("aarch64", "arm64"):
        return Path("/dev/kvm").exists()
    try:
        text = Path("/proc/cpuinfo").read_text()
    except OSError:
        return False
    return any(flag in text.split() for flag in ("vmx", "svm"))


def _storage_free_gb(path: Path) -> float:
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free / 1024**3


def inspect_preflight(
    cfg: Config,
    *,
    storage_path: Path | None = None,
    iso_path: str | None = None,
    deps: dict[str, DepCheck] | None = None,
) -> PreflightReport:
    """Read-only probe for setup and a restored Windows guest's first boot."""
    from winpodx.core.storage_migration import (
        DEFAULT_STORAGE_RELPATH,
        default_target_path,
        get_volume_mountpoint,
        resolve_named_volume,
    )
    from winpodx.utils.deps import check_all, check_backend_daemon, check_compose_provider

    checks = deps if deps is not None else check_all()
    backend = cfg.pod.backend
    if backend not in ("podman", "docker"):
        return assess_preflight(
            PreflightFacts(detect_host_state(), True, 8, 100, 0, 0, backend, checks, True, False)
        )
    dep = checks.get(backend)
    from winpodx.core.pod import remote
    from winpodx.core.pod.remote import runtime_env

    if remote.is_remote(cfg) and remote.facts(cfg) is None:
        return PreflightReport(
            (
                PreflightIssue(
                    "ssh",
                    tr("Cannot reach pod host {host} over ssh.").format(host=cfg.pod.ssh_host),
                    False,
                ),
            ),
            (),
        )
    if dep is not None and dep.found and dep.daemon_reachable is None:
        reachable, hint = check_backend_daemon(backend, env=runtime_env(cfg))
        dep = type(dep)(dep.name, dep.found, dep.path, hint or dep.note, reachable)
        checks = {**checks, backend: dep}

    extra: list[PreflightIssue] = []
    volume: str | None = None
    if cfg.pod.storage_path:
        # A server path for a remote pod; ``~`` is the pod host's home.
        target = Path(remote.server_path(cfg, cfg.pod.storage_path))
    else:
        target = None
    if target is None and remote.is_remote(cfg):
        # Named volume on the pod host: its storage is whatever filesystem
        # that podman's graphroot sits on, best approximated by the pod
        # host's own home; no volume inspection from here.
        target = Path(remote.server_path(cfg, "~/" + DEFAULT_STORAGE_RELPATH))
    elif target is None:
        volume = resolve_named_volume(backend) if dep is not None and dep.found else None
        mount = get_volume_mountpoint(backend, volume) if volume is not None else None
        if volume is not None and mount is None:
            extra.append(
                PreflightIssue(
                    "disk",
                    tr("Cannot inspect {backend} storage volume {volume} filesystem.").format(
                        backend=backend, volume=volume
                    ),
                    False,
                )
            )
        target = Path(mount) if mount is not None else storage_path or default_target_path()
    iso_gb = 0.0
    if iso_path and remote.is_remote(cfg):
        extra.append(
            PreflightIssue(
                "iso",
                tr(
                    "A local Windows ISO cannot be staged on a remote pod; let dockur "
                    "download it on {host}, or place custom.iso in its storage directory."
                ).format(host=cfg.pod.ssh_host),
                False,
            )
        )
        iso_path = None
    if iso_path:
        source = Path(iso_path).expanduser()
        try:
            if volume is None and source.resolve() != (target / "custom.iso").resolve():
                iso_gb = source.stat().st_size / 1024**3
            with source.open("rb"):
                pass
        except OSError:
            extra.append(
                PreflightIssue(
                    "iso",
                    tr("Local ISO is missing or unreadable: {source}").format(source=source),
                    False,
                )
            )
    free_gb = float("inf")
    if not any(issue.key == "disk" for issue in extra):
        try:
            if remote.is_remote(cfg):
                free_gb = remote.storage_free_gb(cfg, str(target))
                if free_gb is None:
                    free_gb = float("inf")
            else:
                free_gb = _storage_free_gb(target)
        except OSError:
            extra.append(
                PreflightIssue(
                    "disk",
                    tr("Cannot inspect storage filesystem: {target}").format(target=target),
                    False,
                )
            )
    compose = check_compose_provider(backend)
    existing = cfg.pod.initialized or volume is not None
    disk_gb = 8 if existing else _disk_size_gb(cfg.pod.disk_size)
    download_gb = 0 if iso_path or existing else 8
    rootless = False
    if backend == "podman" and dep is not None and dep.found and dep.daemon_reachable is not False:
        from winpodx.backend.podman import is_rootless_podman

        rootless = is_rootless_podman(cfg)
    facts = PreflightFacts(
        _host_state_for(cfg),
        _cpu_virtualization_for(cfg),
        _host_ram_gib_for(cfg),
        free_gb,
        disk_gb,
        iso_gb + download_gb,
        backend,
        checks,
        compose,
        rootless,
        vm_ram_gb=cfg.pod.ram_gb,
    )
    report = assess_preflight(facts)
    return PreflightReport(report.failures + tuple(extra), report.warnings)


def _disk_size_gb(size: str) -> float:
    number, suffix = int(size[:-1]), size[-1].upper()
    return number * {"M": 1 / 1024, "G": 1, "T": 1024}[suffix]


def require_preflight(
    cfg: Config,
    *,
    storage_path: Path | None = None,
    iso_path: str | None = None,
    deps: dict[str, DepCheck] | None = None,
) -> None:
    """Print advisories and block setup or first boot on prerequisite failures."""
    report = inspect_preflight(cfg, storage_path=storage_path, iso_path=iso_path, deps=deps)
    for issue in report.warnings:
        print(tr("WARNING: {warning}").format(warning=issue.detail), file=sys.stderr)
    if not report.ready:
        raise RuntimeError(report.message())


@dataclass
class HostState:
    """Snapshot of the host bits the setup wizard cares about."""

    in_kvm_group: bool
    """True iff the current user is a member of the ``kvm`` group."""

    kvm_group_exists: bool
    """True iff a ``kvm`` group exists on the host."""

    dev_kvm_present: bool
    """True iff ``/dev/kvm`` exists (host kernel exposes KVM)."""

    dev_kvm_readable: bool
    """True iff the current user can open ``/dev/kvm`` and query its API."""

    subuid_configured: bool
    """True iff ``/etc/subuid`` has an entry for the current user."""

    subgid_configured: bool
    """True iff ``/etc/subgid`` has an entry for the current user."""

    kvm_module_persistent: bool
    """True iff ``/etc/modules-load.d/`` has any file naming kvm_intel /
    kvm_amd, so the module loads at boot without a manual modprobe."""

    dev_kvm_error: str = ""
    """Probe failure that changing the user's device permissions would not fix."""

    @property
    def kvm_access_ok(self) -> bool:
        """Whether this user can actually open ``/dev/kvm`` right now.

        ``kvm`` group membership is ONE mechanism for granting this, not the
        requirement itself. Distros that ship ``/dev/kvm`` world-accessible via
        a 0666 udev rule grant it with no group at all, so treating membership
        as its own requirement fails a check the user cannot act on -- and a
        ``usermod`` plus re-login there would change nothing.
        """
        return self.dev_kvm_present and self.dev_kvm_readable

    @property
    def kvm_group_fixable(self) -> bool:
        return (
            not self.kvm_access_ok
            and not self.dev_kvm_error
            and not self.in_kvm_group
            and self.kvm_group_exists
        )

    @property
    def blocking_failures(self) -> list[str]:
        """Field names that genuinely prevent a Windows install.

        Single source of truth for "is the host ready", so the CLI wizard, the
        Qt wizard and ``doctor`` cannot drift into disagreeing about it.
        """
        blocking: list[str] = []
        if not self.dev_kvm_present:
            blocking.append("dev_kvm_present")
        elif not self.kvm_access_ok:
            blocking.append("dev_kvm_readable")
            if self.kvm_group_fixable:
                blocking.append("in_kvm_group")
        if not self.subuid_configured:
            blocking.append("subuid_configured")
        if not self.subgid_configured:
            blocking.append("subgid_configured")
        return blocking

    @property
    def is_complete(self) -> bool:
        """All host setup the wizard owns is in place.

        ``/dev/kvm`` presence is host-kernel level and the wizard cannot fix it
        (enable virt in firmware / modprobe), but rootless KVM is meaningless
        without it, so it still counts.
        """
        return not self.blocking_failures

    @property
    def missing_fixable(self) -> list[str]:
        """Human-readable list of items the wizard CAN apply via pkexec."""
        missing: list[str] = []
        if self.kvm_group_fixable:
            missing.append("kvm-group-membership")
        if not self.subuid_configured:
            missing.append("subuid-entry")
        if not self.subgid_configured:
            missing.append("subgid-entry")
        if self.dev_kvm_present and not self.kvm_module_persistent:
            missing.append("kvm-module-persistence")
        return missing


def _current_username() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _user_in_group(group: str) -> bool:
    try:
        user = _current_username()
        return any(
            g.gr_name == group and (os.getuid() in g.gr_mem or user in g.gr_mem)
            for g in grp.getgrall()
        )
    except OSError:
        return False


def _group_exists(group: str) -> bool:
    try:
        grp.getgrnam(group)
        return True
    except KeyError:
        return False


def _subid_has_entry(path: str, username: str) -> bool:
    try:
        text = Path(path).read_text()
    except OSError:
        return False
    for line in text.splitlines():
        if line.startswith(f"{username}:"):
            return True
    return False


def _kvm_module_persistent() -> bool:
    """Look for any modules-load.d entry that names kvm_intel / kvm_amd."""
    for conf_dir in ("/etc/modules-load.d", "/usr/lib/modules-load.d"):
        try:
            entries = list(Path(conf_dir).iterdir())
        except (OSError, FileNotFoundError):
            continue
        for entry in entries:
            try:
                content = entry.read_text()
            except OSError:
                continue
            if "kvm_intel" in content or "kvm_amd" in content or "kvm\n" in content:
                return True
    return False


def _probe_kvm(dev_kvm: Path) -> tuple[bool, str]:
    """Query the device API without creating a VM or changing host state."""
    try:
        fd = os.open(dev_kvm, os.O_RDWR)
    except OSError as exc:
        if exc.errno == errno.EACCES and not os.access(dev_kvm, os.R_OK | os.W_OK):
            return False, ""
        return False, exc.strerror or str(exc)
    try:
        version = fcntl.ioctl(fd, 0xAE00)  # KVM_GET_API_VERSION
    except OSError as exc:
        return False, exc.strerror or str(exc)
    finally:
        os.close(fd)
    if version != 12:
        return False, tr("Unsupported KVM API version: {version}").format(version=version)
    return True, ""


def detect_host_state() -> HostState:
    """Read-only probe of host setup state.

    Pure inspection -- never modifies the system, never raises on missing
    files / unreadable paths. Safe to call from any context (CLI flow,
    GUI startup, doctor command)."""
    user = _current_username()
    dev_kvm = Path("/dev/kvm")
    dev_kvm_present = dev_kvm.exists()
    dev_kvm_readable, dev_kvm_error = _probe_kvm(dev_kvm) if dev_kvm_present else (False, "")

    return HostState(
        in_kvm_group=_user_in_group("kvm"),
        kvm_group_exists=_group_exists("kvm"),
        dev_kvm_present=dev_kvm_present,
        dev_kvm_readable=dev_kvm_readable,
        subuid_configured=_subid_has_entry("/etc/subuid", user),
        subgid_configured=_subid_has_entry("/etc/subgid", user),
        kvm_module_persistent=_kvm_module_persistent(),
        dev_kvm_error=dev_kvm_error,
    )
