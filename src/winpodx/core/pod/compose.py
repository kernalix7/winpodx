# SPDX-License-Identifier: MIT
"""Compose template generation for Podman/Docker backends."""

from __future__ import annotations

import logging
import os
import platform
import secrets
import shutil
import string
import tempfile
from pathlib import Path
from typing import Final

from winpodx.core.agent import AGENT_PORT
from winpodx.core.config import Config
from winpodx.core.devices import (
    host_device_nodes,
    parse_entries,
    qemu_device_args,
)
from winpodx.core.guest_disk import GUEST_SMB_PORT, SMB_HOST_PORT
from winpodx.core.i18n import tr
from winpodx.core.pod import remote
from winpodx.core.pod.extra_ports import parse_extra_ports
from winpodx.utils.btrfs import host_storage_is_ssd
from winpodx.utils.paths import bundle_dir, config_dir
from winpodx.utils.specs import TuningHostFacts

# Two storage-volume modes are now supported (v0.4.x post-#122):
#
#   1. Named volume (legacy default for users created before storage_path
#      existed). compose has a top-level `volumes:` section declaring
#      `winpodx-data:` and the service mounts it as `winpodx-data:/storage:Z`.
#      The Windows raw disk image lives at podman's graph-root volume path,
#      which on btrfs hosts inherits Copy-on-Write — the cause of #121,
#      #122. Existing users keep this mode until they explicitly run
#      `winpodx setup --migrate-storage`.
#
#   2. Bind mount (default for fresh installs). compose has NO top-level
#      `volumes:` section; the service mounts `<storage_path>:/storage:Z`
#      directly from a host-local directory winpodx owns
#      (`~/.local/share/winpodx/storage` by default). Setup applies
#      `chattr +C` on that directory before populating it, so the Windows
#      raw disk image inherits NoCoW from the parent directory at the
#      moment dockur first writes to it. Other podman workloads on the
#      same host are completely unaffected — the +C flag only touches
#      our specific directory.
#
# `_render_storage_blocks` chooses between the two based on
# `cfg.pod.storage_path`: empty → named volume, non-empty → bind mount.

_COMPOSE_TEMPLATE_BASE = """\
name: "winpodx"
{top_volumes}services:
  windows:
    image: {image}
    container_name: {container_name}
    environment:
      VERSION: "{win_version}"
      RAM_SIZE: "{ram}G"
      CPU_CORES: "{cpu}"
      DISK_SIZE: "{disk_size}"
{disk_rotation_env}      DISK_TYPE: "{disk_type}"
      USERNAME: "{user}"
      PASSWORD: "{password}"
      HOME: "{home}"
      LANGUAGE: "{language}"
      REGION: "{region}"
      KEYBOARD: "{keyboard}"
      TZ: "{timezone}"
{network_env}      ADAPTER: "{adapter}"
      MTU: "{mtu}"
{usb_env}      VGA: "{vga}"
      CPU_FLAGS: "{cpu_flags}"
      VMX: "{vmx}"
      HV: "{hv}"
      RNG: "{rng}"
{vm_env}      BALLOONING: "N"
      ARGUMENTS: "{qemu_arguments}"
      SAMBA: "N"
      USER_PORTS: "{user_ports}"
    volumes:
      - {storage_mount}
      - {oem_dir}:/oem:Z
{extra_volumes}    ports:
      - "127.0.0.1:{rdp_port}:3389/tcp"
      - "127.0.0.1:{rdp_port}:3389/udp"
      - "127.0.0.1:{vnc_port}:8006"
      - "127.0.0.1:{agent_port}:{agent_port}/tcp"
      - "127.0.0.1:{smb_port}:445/tcp"
{extra_port_lines}    devices:
{device_nodes}    cap_add:
      - NET_ADMIN
{security_opt}"""

_COMPOSE_PODMAN_EXTRAS = """\
    group_add:
      - keep-groups
    annotations:
      run.oci.keep_original_groups: "1"
"""

# Remote pod: podman-compose drives the pod host's podman as a remote client,
# which refuses `--group-add keep-groups` ("not supported in remote mode").
# The crun annotation is what actually keeps the supplementary groups and
# goes through fine, so a remote pod keeps it and drops the flag.
_COMPOSE_PODMAN_REMOTE_EXTRAS = """\
    annotations:
      run.oci.keep_original_groups: "1"
"""

_COMPOSE_TEMPLATE_FOOTER = """\
    stop_grace_period: 2m
    restart: unless-stopped
"""


def _build_compose_template(backend: str, *, remote_pod: bool = False) -> str:
    """Assemble the compose template string for the given backend."""
    template = _COMPOSE_TEMPLATE_BASE
    if backend == "podman":
        template += _COMPOSE_PODMAN_REMOTE_EXTRAS if remote_pod else _COMPOSE_PODMAN_EXTRAS
    template += _COMPOSE_TEMPLATE_FOOTER
    return template


def _tuning_facts(cfg: Config) -> TuningHostFacts | None:
    """Host facts ``detect_tuning_capability`` should use instead of /proc.

    ``None`` for a local pod (probe this machine). For a remote pod the VM
    runs on the pod host, so its CPU flags decide ``+invtsc`` and its kernel
    decides io_uring; an unreachable host is an error, not a silent fall-back
    to this machine's capabilities -- ``+invtsc`` on a CPU without it stops
    QEMU at boot.
    """
    if not remote.is_remote(cfg):
        return None
    host = remote.tuning_host_facts(cfg)
    if host is None:
        raise remote.RemoteError(
            f"cannot reach pod host {cfg.pod.ssh_host!r} over ssh to tune the VM for its CPU"
        )
    return host


def _cpu_flags_for_host(cfg: Config | None = None) -> str:
    """Return the dockur ``CPU_FLAGS:`` env value for the host + profile.

    This replaces the older approach of injecting ``-cpu host,<sub-flags>``
    through ``ARGUMENTS``. dockur's ``proc.sh`` already exposes a
    ``CPU_FLAGS`` env var that gets appended to its own
    ``-cpu $CPU_MODEL,$CPU_FEATURES,$CPU_FLAGS`` assembly line, so the
    right place for our additions is that env var, not ARGUMENTS.

    Going through ``CPU_FLAGS`` avoids:

    * the ``proc.sh:137`` strip-and-slice bug -- if there's no
      ``-cpu host,...`` token in ARGUMENTS, the strip code path never
      runs, so the ``${args::-1}`` bash slice on an empty string never
      executes. The ``-msg timestamp=on`` marker workaround from #287
      is no longer needed.
    * duplication with dockur's Hyper-V enlightenments. dockur emits
      ``hv_passthrough`` (default ``HV=Y``) + a conditional
      ``-hv-evmcs`` when the host CPU can't actually nest. Our PR #281
      explicitly added ``hv-evmcs`` on top, which produced QEMU 10's
      ``Ambiguous CPU model string`` warning. dockur owns the hv-*
      set; we no longer touch it.

    Returns a comma-separated string of sub-flags suitable for the
    ``CPU_FLAGS:`` compose env. Empty string for aarch64 (dockur picks
    the right CPU on ARM hosts).

    Sub-flags we still emit:

    * ``arch_capabilities=off`` on x86 (#141 / #140 history -- Windows
      guest crashes when the Intel-only capability bits leak through).
    * ``+invtsc`` (#215) when the host CPU supports invariant TSC --
      not part of dockur's defaults, our addition.

    Sub-flags we now delegate to dockur:

    * ``hv-*`` enlightenments (HV=Y default)
    * ``hv-evmcs`` (conditional disable by dockur)
    * ``+vmx`` / ``+svm`` nested-virt (``VMX=Y`` env -- see
      :func:`_vmx_env_for_host`)
    """
    if cfg is None:
        return "" if platform.machine() == "aarch64" else "arch_capabilities=off"
    if _pod_host_machine(cfg) == "aarch64":
        return ""

    sub_flags: list[str] = ["arch_capabilities=off"]

    from winpodx.utils.specs import detect_tuning_capability, recommend_tuning_profile

    cap = detect_tuning_capability(
        vm_cpu_cores=cfg.pod.cpu_cores, vm_ram_gb=cfg.pod.ram_gb, host_facts=_tuning_facts(cfg)
    )
    profile = recommend_tuning_profile(cap, user_pref=cfg.pod.tuning_profile)

    if cap.invtsc:
        # Host capability (incl. our clocksource cross-check) says invtsc is
        # genuinely safe here. Whether *we* emit `+invtsc` is still gated on
        # the user's tuning_profile (`profile.apply_invtsc`) -- but if the
        # user profile suppresses it (e.g. "off"), we deliberately do NOT
        # override dockur's own `+invtsc` (see below): the host is fine, so
        # there's nothing to correct.
        if profile.apply_invtsc:
            sub_flags.append("+invtsc")
    else:
        # cap.invtsc is False -- either the CPU genuinely lacks invariant
        # TSC, or (the dangerous case this guards against) the kernel's own
        # boot-time cross-core sync check already rejected the TSC despite
        # CPUID reporting constant_tsc/nonstop_tsc (see
        # detect_tuning_capability's clocksource cross-check). Either way,
        # profile.apply_invtsc is always False too here (recommend_tuning_profile
        # gates it on cap.invtsc), so this is unconditional, not profile-gated.
        #
        # dockur's base image (qemus/qemu's proc.sh, configureKvmAmdFeatures /
        # configureKvmIntelFeatures) independently adds its own `+invtsc` to
        # CPU_FEATURES whenever the host reports `tsc_scale` (AMD) /
        # `tsc_scaling` (Intel) -- a check that never cross-checks the
        # kernel's clocksource verdict either, so it can (and on the host
        # that motivated this fix, does) add `+invtsc` regardless of our own
        # verdict. dockur assembles `-cpu $CPU_MODEL,$CPU_FEATURES,$CPU_FLAGS`,
        # so our CPU_FLAGS always lands after dockur's own CPU_FEATURES in the
        # final string, and QEMU applies `-cpu` sub-flags left-to-right with
        # the last occurrence of a feature winning -- so merely omitting our
        # own `+invtsc` is not enough to stop the guest from getting one
        # anyway. Explicitly emitting `-invtsc` overrides it. Harmless no-op
        # on hosts where dockur didn't add it either.
        sub_flags.append("-invtsc")

    # Bare-metal compatibility mode (#246): hide the KVM/QEMU hypervisor
    # signature from the guest so software that refuses to run under a detected
    # hypervisor works (Nvidia GPU-passthrough "code 43", launch-gate VM
    # checks). Default ON — only an explicit `disguise_hypervisor = false`
    # turns it off (cfg.pod.disguise_active resolves the tri-state). Independent
    # of the tuning profile.
    if cfg.pod.disguise_active:
        sub_flags.extend(_disguise_cpu_flags())

    return ",".join(sub_flags)


def _disguise_cpu_flags() -> list[str]:
    """``-cpu`` sub-flags that hide the KVM/QEMU hypervisor from the guest (#246).

    * ``-hypervisor`` — clear CPUID leaf-1 ECX bit 31 (the "hypervisor present"
      bit): the primary trigger for Nvidia code 43 and launch-gate VM checks.
    * ``kvm=off`` — drop the ``KVMKVMKVM`` signature + KVM paravirt CPUID leaves.
    * ``-kvm-pv-*`` — explicitly mask the individual KVM paravirt features.

    All five are plain, well-established ``-cpu`` properties that don't touch
    dockur's Hyper-V enlightenment set (``HV=Y``), so they're safe to apply by
    default. ``hv-vendor-id`` was deliberately dropped: the ``0x40000000``
    vendor leaf already reads clean once the present bit is cleared (al-khaser
    flags it GOOD), and stamping the hv vendor string is the one knob that
    risks colliding with dockur's hv flags (QEMU's "Ambiguous CPU model"). The
    Hyper-V perf enlightenments stay on (Windows keys those off the
    ``0x40000001 = "Hv#1"`` interface leaf). Does NOT defeat kernel-mode
    anti-cheat (out of scope, #246) — signature-level only.
    """
    return [
        "-hypervisor",
        "kvm=off",
        "-kvm-pv-eoi",
        "-kvm-pv-unhalt",
        "-kvm-pv-tlb-flush",
        "-kvm-asyncpf",
    ]


def _vmx_env_for_host(cfg: Config | None = None) -> str:
    """Return the dockur ``VMX:`` env value (``Y`` or ``N``).

    dockur's ``proc.sh`` reads ``VMX`` (default ``N``) and handles the
    ``+vmx`` / ``+svm`` / ``-hv-evmcs`` matrix per CPU vendor itself.
    Our #245 ``apply_nested_virt`` flag now maps directly to this env
    var -- dockur does the actual CPU sub-flag selection.

    Returns ``"Y"`` when the resolved tuning profile wants nested virt
    and the host kernel has nested-KVM exposed. ``"N"`` otherwise.
    """
    if cfg is None:
        return "N"

    from winpodx.utils.specs import detect_tuning_capability, recommend_tuning_profile

    cap = detect_tuning_capability(
        vm_cpu_cores=cfg.pod.cpu_cores, vm_ram_gb=cfg.pod.ram_gb, host_facts=_tuning_facts(cfg)
    )
    profile = recommend_tuning_profile(cap, user_pref=cfg.pod.tuning_profile)
    return "Y" if profile.apply_nested_virt else "N"


def _qemu_arguments_for_host(cfg: Config | None = None) -> str:
    """Return the ``ARGUMENTS:`` env value -- non-CPU QEMU args only.

    After the #287 refactor, CPU-related sub-flags (``arch_capabilities``,
    ``+invtsc``, etc.) live in the dedicated ``CPU_FLAGS`` env via
    :func:`_cpu_flags_for_host`, and since #853 the RNG device belongs to the
    base image (see :func:`_rng_env`). What is left here are the QEMU args that
    have no env of their own: host device passthrough and the disguise's
    SMBIOS / ACPI table injection.
    """
    if cfg is None:
        return ""

    extra_args: list[str] = []

    # Host device passthrough (#286). Device ids are hex-validated by config,
    # so no YAML/shell-dangerous chars reach the ARGUMENTS scalar.
    #
    # USB is live-only and needs NO QEMU arg here: it hot-plugs through dockur's
    # own `-monitor` (see core/devices.live_attach) and rides dockur's existing
    # `qemu-xhci` controller. We only expose the USB bus via a bind-mount (see
    # _extra_volumes_block). USB is never boot-added (an unplugged `-device
    # usb-host` would abort QEMU boot). PCI VFIO can't be hot-plugged into a
    # container-QEMU, so it IS boot-added and needs a recreate.
    devs = parse_entries(cfg.pod.devices)
    pci = [d for d in devs if d.dtype == "pci"]
    if pci:
        extra_args += qemu_device_args(pci)

    # Bare-metal disguise (#246, T1): mirror the host's real SMBIOS/DMI into
    # the guest so Win32_ComputerSystem / the SMBIOS tables report a genuine
    # bare-metal identity instead of QEMU / SeaBIOS. x86 only (dockur owns the
    # aarch64 firmware).
    if cfg.pod.disguise_active and _pod_host_machine(cfg) != "aarch64":
        extra_args += _disguise_smbios_args(cfg)

    # Synthetic-sensor SSDT (#246): inject a thermal zone so the guest exposes
    # MSAcpi_ThermalZoneTemperature / ThermalZoneInformation (al-khaser's
    # Current-Temperature / ThermalZoneInfo probes). The compiled AML ships only
    # inside the patched-QEMU disguise image, so gate on that image being in use
    # (max + disguise_image set) -- otherwise the file wouldn't exist and QEMU
    # would abort on boot.
    if cfg.pod.disguise_max and cfg.pod.disguise_image and platform.machine() != "aarch64":
        extra_args += ["-acpitable", "file=/usr/share/qemu/winpodx-ssdt-sensors.aml"]
        # WSMT (Windows SMM Security Mitigations Table): al-khaser flags its
        # absence; QEMU never emits one, so inject the synthetic one baked into
        # the disguise image.
        extra_args += ["-acpitable", "file=/usr/share/qemu/winpodx-wsmt.aml"]

    return " ".join(extra_args)


# dockur owns the rotation contract: qemus/qemu's src/disk.sh defaults
# DISK_ROTATION to "1" and stamps it on each disk as
# `rotation_rate=$DISK_ROTATION` for both ide-hd and scsi-hd. That per-device
# property beats a `-global`, so the `-global <driver>.rotation_rate=1` we used
# to emit for #606 never actually decided anything -- and because dockur's
# default is 1, `pod.ssd = False` still gave the guest a non-rotational disk
# (#855). Drive the env instead. 7200 is the conventional rpm for "spinning";
# any value above 1 reads as rotational to Windows.
_DISK_ROTATION_SSD: Final = "1"
_DISK_ROTATION_HDD: Final = "7200"


def _rng_env(cfg: Config) -> str:
    """``RNG:`` env -- ``N`` only at max disguise.

    The base image owns device creation; for example, qemu-arm 7.48 skips
    virtio-rng in Windows boot mode even with RNG enabled. WinPodX must not
    append a second device or override the image's driver policy (#853).
    """
    return "N" if cfg.pod.disguise_max else "Y"


def _vm_env(cfg: Config) -> str:
    """Render the x86 base image's hypervisor CPU-bit switch (#853)."""
    if platform.machine() == "aarch64":
        return ""
    value = "N" if cfg.pod.disguise_max else "Y"
    return f'      VM: "{value}"\n'


def _disk_rotation_env(cfg: Config) -> str:
    """Rendered ``DISK_ROTATION:`` line, or an empty string to omit it."""
    rotation = _disk_rotation(cfg)
    if rotation is None:
        return ""
    return f'      DISK_ROTATION: "{rotation}"\n'


def _disk_rotation(cfg: Config) -> str | None:
    """``DISK_ROTATION`` for the guest disk, or ``None`` to leave it unset.

    ``pod.ssd`` is tri-state: ``True``/``False`` are explicit user choices, and
    ``None`` (the default) asks the host what its own storage is. When the host
    cannot be mapped to a single disk -- a span across mixed media, a network
    source -- there is no honest answer, so the env is omitted and the base
    image's own default applies.
    """
    if cfg.pod.ssd is None:
        from winpodx.core.pod import remote
        from winpodx.utils.paths import data_dir

        if remote.is_remote(cfg):
            # The storage is on the pod host; this machine can't stat it.
            # Leave it to the base image or an explicit ``pod.ssd``.
            return None
        target = Path(cfg.pod.storage_path).expanduser() if cfg.pod.storage_path else data_dir()
        detected = host_storage_is_ssd(target)
        if detected is None:
            return None
        return _DISK_ROTATION_SSD if detected else _DISK_ROTATION_HDD
    return _DISK_ROTATION_SSD if cfg.pod.ssd else _DISK_ROTATION_HDD


def _host_dmi_field(name: str, cfg: Config | None = None) -> str | None:
    """Read one ``/sys/class/dmi/id/<name>`` field if it is safe to embed.

    Returns ``None`` when the field is unreadable (e.g. inside a container with
    no DMI) or when its value contains a character that would break dockur's
    space-split ``ARGUMENTS`` env or the comma-delimited ``-smbios`` arg — a
    space, comma, ``=`` or quote. A product string with spaces (e.g. a
    marketing name like ``Some Laptop 9000``) is skipped rather than mangled;
    the space-free vendor / model codes are what carry the disguise. Serial /
    UUID / asset-tag fields are never read (root-only, and reading them would
    leak the host serial and perturb the digital-licence hash).
    """
    if cfg is not None and remote.is_remote(cfg):
        # The VM runs on the pod host; its identity is what the guest should mirror.
        snapshot = remote.facts(cfg)
        val = snapshot.dmi.get(name, "") if snapshot is not None else ""
    else:
        try:
            val = (Path("/sys/class/dmi/id") / name).read_text(encoding="utf-8").strip()
        except OSError:
            return None
    if not val or not all(c.isalnum() or c in "._/+-" for c in val):
        return None
    return val


def _smbios_safe(val: str | None) -> str | None:
    """Collapse a host string to a space-free, shell/comma-safe SMBIOS token.

    dockur splits its ``ARGUMENTS`` env on spaces and ``-smbios`` is
    comma-delimited, so a value may carry no space, comma, ``=`` or quote. A
    space becomes ``-`` (so a multi-word model keeps its shape) and any other
    unsafe character is dropped, mirroring ``_host_dmi_field``'s safe set.
    """
    if not val:
        return None
    out: list[str] = []
    for c in val:
        if c.isalnum() or c in "._/+-":
            out.append(c)
        elif c == " ":
            out.append("-")
    token = "".join(out).strip("-")
    while "--" in token:
        token = token.replace("--", "-")
    return token or None


def _host_cpu_smbios(cfg: Config | None = None) -> tuple[str | None, str | None]:
    """Read the host CPU vendor + model from ``/proc/cpuinfo`` for SMBIOS type 4.

    QEMU's default type-4 (processor) structure reports ``QEMU`` as the
    manufacturer and the machine type (``pc-q35-…``) as the version;
    al-khaser's ``qemu_firmware_SMBIOS`` flags the literal ``QEMU`` anywhere in
    the SMBIOS. Returns ``(manufacturer, version)`` from the CPU's vendor string
    (``GenuineIntel`` / ``AuthenticAMD``) and marketing model name -- values that
    millions of machines share, so they are not host-identifying (like the disk
    model, never a serial / UUID). Either element is ``None`` when unreadable.
    """
    vendor: str | None = None
    model: str | None = None
    if cfg is not None and remote.is_remote(cfg):
        snapshot = remote.facts(cfg)
        if snapshot is None:
            return None, None
        return _smbios_safe(snapshot.cpu_vendor_id), _smbios_safe(snapshot.cpu_model)
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8")
    except OSError:
        return None, None
    for line in text.splitlines():
        if vendor is None and line.startswith("vendor_id"):
            vendor = line.split(":", 1)[1].strip()
        elif model is None and line.startswith("model name"):
            model = line.split(":", 1)[1].strip()
        if vendor and model:
            break
    return _smbios_safe(vendor), _smbios_safe(model)


def _disguise_smbios_args(cfg: Config | None = None) -> list[str]:
    """`-smbios` args mirroring the host's real (shell-safe) DMI fields (#246).

    Overrides QEMU's default SMBIOS (which leaks ``QEMU`` / ``SeaBIOS``) with
    the host's actual vendor + model strings, so the guest presents the real
    machine's identity. Best-effort: any field that's unreadable or has unsafe
    characters is omitted, and an empty result (no DMI on this host) leaves
    QEMU's defaults untouched.
    """
    sys_vendor = _host_dmi_field("sys_vendor", cfg)
    product = _host_dmi_field("product_name", cfg)
    board_vendor = _host_dmi_field("board_vendor", cfg)
    board = _host_dmi_field("board_name", cfg)
    bios_vendor = _host_dmi_field("bios_vendor", cfg)
    bios_version = _host_dmi_field("bios_version", cfg)
    bios_date = _host_dmi_field("bios_date", cfg)
    chassis_vendor = _host_dmi_field("chassis_vendor", cfg)

    args: list[str] = []
    t0 = []
    if bios_vendor:
        t0.append(f"vendor={bios_vendor}")
    if bios_version:
        t0.append(f"version={bios_version}")
    if bios_date:
        t0.append(f"date={bios_date}")
    if t0:
        args += ["-smbios", "type=0," + ",".join(t0)]
    t1 = []
    if sys_vendor:
        t1.append(f"manufacturer={sys_vendor}")
    if product:
        t1.append(f"product={product}")
    if t1:
        args += ["-smbios", "type=1," + ",".join(t1)]
    t2 = []
    if board_vendor:
        t2.append(f"manufacturer={board_vendor}")
    if board:
        t2.append(f"product={board}")
    if t2:
        args += ["-smbios", "type=2," + ",".join(t2)]
    if chassis_vendor:
        args += ["-smbios", f"type=3,manufacturer={chassis_vendor}"]
    # Type 4 (Processor): QEMU defaults to manufacturer "QEMU" + version
    # "pc-q35-<ver>", both VM tells (al-khaser's qemu_firmware_SMBIOS flags the
    # literal "QEMU"). Override with the host CPU's vendor + model so the
    # processor structure reads as a real CPU.
    cpu_manufacturer, cpu_version = _host_cpu_smbios(cfg)
    t4 = []
    if cpu_manufacturer:
        t4.append(f"manufacturer={cpu_manufacturer}")
    if cpu_version:
        t4.append(f"version={cpu_version}")
    if t4:
        args += ["-smbios", "type=4," + ",".join(t4)]
    return args


def _yaml_escape(val: str) -> str:
    """Escape a value for safe embedding in a YAML double-quoted string."""
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("{", "{{")
        .replace("}", "}}")
    )


def _find_oem_dir() -> str:
    """Return a user-writable OEM directory for the compose bind mount.

    Two regimes:

    1. **Bundle dir is user-writable** (curl install, source checkout,
       Nix profile install -- anything where the user owns the bundle
       tree). Return bundle path directly. No copy needed: Podman's
       ``:Z`` relabel works fine because the user owns the source.
       Avoids the parent-dir traversal problem ``~/.config/winpodx/``
       under umask 077 introduces -- dockur's in-container OEM-copy
       step runs as a non-root sub-UID that can't traverse a 0700
       ancestor (PR #95 / #266 / #267 history).

    2. **Bundle dir is read-only to current user** (RPM/wheel install
       under ``/usr/share/winpodx/`` -- root-owned, world-readable
       only). Copy the OEM tree into ``~/.config/winpodx/oem/`` and
       return that. Necessary because rootless Podman can't lsetxattr
       root-owned files for ``:Z`` (pgarciaq's GH-93). Files are
       chmod'd 0644 + dirs 0755 after copy so dockur's in-container
       ``cp`` can read regardless of the user's umask.

    #254's original P1 (timezone wiring) collapsed both regimes into a
    single always-copy path so we could drop ``timezone.txt`` next to
    the OEM scripts. That re-introduced the parent-dir traversal
    problem on hosts with a 0700 ``~/.config/winpodx/`` (#266 / #267
    user report). Switched to dockur's native ``TZ`` env var for
    timezone wiring instead, which means the OEM dir no longer needs
    per-config content -- so we can restore the two-regime layout.

    Falls back to the user OEM path string when the bundle OEM dir is
    missing (broken install), so callers still get a path for error
    messages.
    """
    bundle_oem = bundle_dir() / "config" / "oem"

    # Case 1 -- user owns the bundle. Use it directly.
    if bundle_oem.is_dir() and os.access(bundle_oem, os.R_OK | os.W_OK):
        return str(bundle_oem)

    # Case 2 -- bundle is read-only (or missing). Copy into user space.
    user_oem = config_dir() / "oem"
    if not bundle_oem.is_dir():
        return str(user_oem)

    user_oem.mkdir(parents=True, exist_ok=True, mode=0o755)
    try:
        os.chmod(user_oem, 0o755)
    except OSError:
        pass

    for item in bundle_oem.iterdir():
        dest = user_oem / item.name
        if item.is_dir():
            shutil.copytree(item, dest, dirs_exist_ok=True)
            for root_dir, _dirs, files in os.walk(dest):
                root_path = Path(root_dir)
                try:
                    os.chmod(root_path, 0o755)
                except OSError:
                    pass
                for f in files:
                    try:
                        os.chmod(root_path / f, 0o644)
                    except OSError:
                        pass
        else:
            shutil.copy2(item, dest)
            try:
                os.chmod(dest, 0o644)
            except OSError:
                pass

    return str(user_oem)


def _render_storage_blocks(cfg: Config) -> tuple[str, str]:
    """Return ``(top_volumes_block, storage_mount_line)`` for the compose template.

    - ``top_volumes_block`` is either an empty string (bind-mount mode,
      no top-level ``volumes:`` section) or
      ``"volumes:\\n  winpodx-data:\\n"`` (named-volume mode).
    - ``storage_mount_line`` is the value that goes after ``- `` in the
      service ``volumes:`` list — either ``"winpodx-data:/storage:Z"`` or
      ``"<expanded_storage_path>:/storage:Z"``.

    The choice keys off ``cfg.pod.storage_path``:

    - empty string → named volume (legacy compat for users who installed
      before the field existed).
    - non-empty → bind mount at that absolute path (after ``~`` expansion).

    Bind-mount paths are written verbatim into compose (no YAML escape)
    because the field is a controlled filesystem path generated by
    ``winpodx setup``, not free-form user input. We do reject obviously
    unsafe values (containing newlines, leading whitespace, or unbalanced
    braces) by falling back to the named volume.
    """
    raw = (cfg.pod.storage_path or "").strip()
    if not raw:
        return "volumes:\n  winpodx-data:\n", "winpodx-data:/storage:Z"

    # Defence against hand-edited config: a path with newline / quote /
    # brace would corrupt the compose YAML; a colon would split as a
    # second mount target (e.g., `/tmp/x:/etc/shadow` would mount
    # /etc/shadow under /storage:Z). Drop to named volume on any of
    # these. Linux bind-mount paths legitimately never need any of
    # these characters.
    if any(c in raw for c in "\n\r\"':") or "{" in raw or "}" in raw:
        return "volumes:\n  winpodx-data:\n", "winpodx-data:/storage:Z"

    # ``~`` is the home of the machine podman runs on -- the pod host for a
    # remote pod -- since that is where the bind source is created.
    expanded = remote.server_path(cfg, raw)
    return "", f"{expanded}:/storage:Z"


def _resolve_timezone_for_compose(cfg: Config) -> str:
    """Resolve ``cfg.pod.timezone`` to the value passed to dockur's TZ env.

    dockur's ``TZ`` env var accepts an IANA name and translates it
    internally to the Windows ``<TimeZone>`` element written into the
    Sysprep unattend.xml. We just hand it whatever the user configured
    (or autodetect from the host if the field is empty).

    Empty string in -> host autodetect via :func:`utils.locale.detect_timezone`.
    Non-empty IANA name in -> pass through verbatim.
    Non-empty Windows TZ ID in (no ``/``) -> pass through. dockur tolerates
    Windows TZ IDs directly; older dockur builds may not, in which case
    users on niche territories the CLDR 001 wildcard doesn't cover need
    to set an IANA name instead.
    """
    raw = (cfg.pod.timezone or "").strip()
    if raw:
        return raw
    from winpodx.utils.locale import detect_timezone

    return detect_timezone()


def _resolve_install_locale(cfg: Config) -> tuple[str, str, str]:
    """Resolve the LANGUAGE / REGION / KEYBOARD values dockur installs with.

    Each field is independent: an empty one is detected from the host, a set
    one passes through. That matters for the common half-configured case —
    someone who picked a keyboard layout but never touched the language should
    keep their layout and still get a guest in their own language (#791).

    Detection is all-or-nothing per :func:`utils.locale.detect_install_locale`,
    which falls back to English when the host locale is missing or outside the
    set dockur accepts.
    """
    from winpodx.utils.locale import detect_install_locale

    language = (cfg.pod.language or "").strip()
    region = (cfg.pod.region or "").strip()
    keyboard = (cfg.pod.keyboard or "").strip()
    if language and region and keyboard:
        return language, region, keyboard

    detected_language, detected_region, detected_keyboard = detect_install_locale()
    return (
        language or detected_language,
        region or detected_region,
        keyboard or detected_keyboard,
    )


def _device_nodes_block(cfg: Config) -> str:
    """Build the indented YAML ``devices:`` list body.

    Always exposes ``/dev/kvm`` + ``/dev/net/tun`` (dockur needs both). For
    PCI passthrough, exposes the VFIO control node plus each assigned device's
    IOMMU-group node. USB is NOT a device node here -- the whole
    ``/dev/bus/usb`` tree is bind-mounted instead (see
    ``_extra_volumes_block``) so devices plugged in *after* container start are
    reachable for live hot-plug. PCI devices without a valid IOMMU group are
    refused before a compose file is generated.
    """
    nodes = ["/dev/kvm", "/dev/net/tun"]
    nodes.extend(
        node for node in host_device_nodes(parse_entries(cfg.pod.devices)) if node != "/dev/bus/usb"
    )
    return "".join(f"      - {node}\n" for node in nodes)


def _extra_volumes_block(cfg: Config) -> str:
    """Bind-mount the host USB bus into the container for live USB (#286).

    Just ``/dev/bus/usb`` -> ``/dev/bus/usb`` so the usbfs nodes (including
    ones plugged in after start) are reachable for a live ``device_add
    usb-host``. We do NOT emit a ``device_cgroup_rules`` entry — the
    device-cgroup controller is unavailable to rootless Podman (winpodx's
    default; it errors "device cgroup rules are not supported in rootless
    mode") and rootless has no cgroup device gate anyway.

    The bind alone is NOT enough on SELinux hosts (openSUSE Tumbleweed,
    Fedora, RHEL): the container's ``container_t`` domain is denied read on
    the host ``usb_device_t`` nodes even when the uid/ACL match (verified —
    ``keep-id`` running as the exact ACL-holder uid still got EACCES). The
    accompanying ``security_opt: label=disable`` (see :func:`_security_opt_block`)
    lifts that confinement so QEMU can open the node. No QMP socket is wired
    here — live attach reuses dockur's own ``-monitor`` (see core/devices).
    Empty when USB is disabled or the host USB bus directory is unavailable.
    """
    if not getattr(cfg.pod, "usb_live", True):
        return ""
    if remote.is_remote(cfg):
        # The bus that would be mounted is the pod host's, while the live
        # USB relays that use it run here; nothing could reach a device.
        return ""
    if not Path("/dev/bus/usb").is_dir():
        logging.getLogger(__name__).warning(
            tr(
                "Host USB bus /dev/bus/usb is unavailable. Skipping the optional USB mount; "
                "Windows VM setup can continue without USB bus passthrough."
            )
        )
        return ""
    return "      - /dev/bus/usb:/dev/bus/usb\n"


def _security_opt_block(cfg: Config, *, usb_mounted: bool) -> str:
    """Build the indented YAML ``security_opt:`` body for device passthrough.

    On SELinux hosts the container's ``container_t`` domain cannot open the
    bind-mounted ``/dev/bus/usb`` usbfs nodes (USB) or ``/dev/vfio/vfio``
    (PCI) — the denial is at the MAC layer, independent of uid/ACL/userns
    (confirmed empirically: a ``keep-id`` container running as the exact
    ACL-holder uid still got "Permission denied"; ``label=disable`` made the
    same read succeed). ``label=disable`` drops SELinux confinement for this
    one container so QEMU can grab the device.

    Scoped to when a passthrough device path is actually exposed (a mounted USB
    bus or a PCI device), so an unavailable USB bus keeps SELinux confinement.
    Harmless no-op on non-SELinux hosts (AppArmor / none):
    Podman just passes the flag through with no effect. Backend-agnostic —
    Docker on SELinux hosts hits the same wall.
    """
    pci = any(d.dtype == "pci" for d in parse_entries(cfg.pod.devices))
    if not (usb_mounted or pci):
        return ""
    return "    security_opt:\n      - label=disable\n"


def _write_disguise_smbios_blob(oem_dir: str) -> str | None:
    """Write the synthetic SMBIOS sensor blob into the OEM dir (#246, T1.5).

    Returns the in-container path for ``-smbios file=`` (``/oem/...``) on
    success, or ``None`` on ANY failure — so a write/encode error never leaves
    a dangling ``-smbios file=`` arg that would abort QEMU boot. The blob holds
    only synthetic descriptor structures (no host serials / live readings); it
    rides the existing ``/oem`` mount.
    """
    try:
        from winpodx.core.pod.smbios import build_disguise_smbios_blob

        blob = build_disguise_smbios_blob()
        blob_file = Path(oem_dir) / "winpodx-smbios.bin"
        blob_file.write_bytes(blob)
        _relabel_blob_for_container(blob_file)
        return "/oem/winpodx-smbios.bin"
    except Exception:  # noqa: BLE001 — disguise must never break compose / boot
        logging.getLogger(__name__).exception(
            "disguise: failed to write SMBIOS blob; continuing without it"
        )
        return None


def _relabel_blob_for_container(blob_file: Path) -> None:
    """Give the freshly-written blob an SELinux label the QEMU container can read.

    The ``/oem`` bind mount uses ``:Z``, which podman relabels to a *private*
    MCS category (``container_file_t:s0:c<x>,c<y>``) **once, at container
    creation**. The disguise blob lives in the package OEM dir, which an
    ``install.sh`` update replaces — so the blob is often re-written *after* the
    container already exists, keeping its default ``home_bin_t`` / user label.
    A confined container then can't read it and QEMU aborts boot
    (``Cannot read SMBIOS file /oem/winpodx-smbios.bin``) → the pod crash-loops.

    Setting the blob to ``container_file_t:s0`` (no MCS category) makes it
    readable by *any* ``:Z`` container, because a private category set dominates
    the empty one. Best-effort: a no-op when SELinux isn't enforcing or ``chcon``
    is missing, and never raises.
    """
    import shutil
    import subprocess

    chcon = shutil.which("chcon")
    if not chcon:
        return
    try:
        subprocess.run(
            [chcon, "-t", "container_file_t", str(blob_file)],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _disguise_disk_size(cfg: Config) -> str:
    """Effective ``DISK_SIZE`` for the compose, bumped to a bare-metal-looking
    size when the disguise is active and the host can safely back it (#246).

    al-khaser / Pafish flag a disk under ~128 GB as a VM tell. The dockur disk
    is **sparse**, so a larger *ceiling* costs ~0 host space up front — it only
    consumes what Windows actually writes. So the gate just needs to guarantee
    that even a fully-written guest can't overfill the host: require the target
    size free, plus a flat 10 GiB floor. (We deliberately do NOT reuse
    ``disk.effective_max_bytes`` here — its reserve is 10 % of the *total*
    filesystem, sized for repeated auto-grows; on a multi-TB host that demanded
    hundreds of GB free just to advertise a 128 GB sparse ceiling, so a host
    with plenty free was wrongly skipped.) Respects an explicit ``disk_max_size``
    cap. When the host can't back it, the size is left as-is + a warning logged.
    """
    cur = cfg.pod.disk_size
    if not cfg.pod.disguise_active:
        return cur
    from winpodx.core.disk import (
        _HOST_RESERVE_FLOOR,
        DiskError,
        _host_free_and_total,
        format_size,
        parse_size,
    )

    target = 128 * (1024**3)  # 128 GiB clears the al-khaser / Pafish thresholds
    try:
        cur_b = parse_size(cur)
    except DiskError:
        return cur
    if cur_b >= target:
        return cur  # already real-looking — never shrink the user's disk

    want = target
    if cfg.pod.disk_max_size:  # honour an explicit user cap
        try:
            want = min(target, parse_size(cfg.pod.disk_max_size))
        except DiskError:
            want = target
    if want <= cur_b:
        return cur  # user cap below the threshold — nothing to do

    ht = _host_free_and_total(cfg)
    if ht is not None:
        free, _total = ht
        if free - _HOST_RESERVE_FLOOR < want:
            logging.getLogger(__name__).warning(
                "disguise: host has %.0f GiB free, need ~%.0f GiB to safely "
                "advertise a bare-metal disk; leaving %s (disk-size VM check "
                "stays). Free up host space or raise cfg.pod.disk_size to hide it.",
                free / (1024**3),
                (want + _HOST_RESERVE_FLOOR) / (1024**3),
                cur,
            )
            return cur
    # ht is None → named-volume / unknown root → host-trusted, bump.
    try:
        return format_size(want)
    except DiskError:
        return cur


def _pod_host_machine(cfg: Config) -> str:
    """``uname -m`` of the machine the container runs on (the pod host for a remote pod)."""
    if not remote.is_remote(cfg):
        return platform.machine()
    snapshot = remote.facts(cfg)
    return snapshot.machine if snapshot and snapshot.machine else platform.machine()


def _build_compose_content(cfg: Config) -> str:
    """Build and return compose YAML content string for *cfg*."""
    password = cfg.rdp.password or generate_password()
    remote_pod = remote.is_remote(cfg)
    template = _build_compose_template(cfg.pod.backend, remote_pod=remote_pod)
    top_volumes, storage_mount = _render_storage_blocks(cfg)
    extra_ports = parse_extra_ports(
        cfg.pod.extra_ports, rdp_port=cfg.rdp.port, vnc_port=cfg.pod.vnc_port
    )
    guest_ports = sorted(
        (port for forward in extra_ports for port in forward.guest_ports()),
        key=lambda port: (int(port.split("/", 1)[0]), port.endswith("/udp")),
    )

    # Bare-metal disguise (#246, T1.5): add the synthetic SMBIOS sensor blob
    # (voltage/temp/fan/cache/slot/port descriptors) via `-smbios file=`. The
    # blob write + the arg are kept together here so the arg is only added when
    # the file actually landed (fail-safe — a missing file would abort boot).
    # The payload is written here and read by the container there: the local
    # dir is where the blob lands, the mount is the pod host's copy that
    # stage_payload() syncs it to.
    oem_dir = _find_oem_dir()
    oem_mount = remote.remote_oem_dir(cfg) if remote_pod else oem_dir
    qemu_args = _qemu_arguments_for_host(cfg)
    machine = _pod_host_machine(cfg)

    # Anti-detection-patched QEMU image (#246, opt-in): at the max level, if the
    # user built + configured a custom image (packaging/qemu-disguise/), use it
    # instead of the pinned one. Its QEMU has the ACPI OEM ("BOCHS"->real) and
    # disk-model ("QEMU HARDDISK"->real) strings patched out — the bits winpodx
    # can't reach via QEMU args. Only honoured at max + on a real image string.
    image = cfg.pod.image
    if cfg.pod.disguise_max:
        disguise_img = cfg.pod.disguise_image.strip()
        if not disguise_img and machine != "aarch64":
            # disguise_image not wired -- e.g. a GUI balanced<->max toggle that
            # cleared the pointer, or max set via `config set` (which doesn't
            # build/wire). Auto-resolve to the canonical patched-image tag if
            # it's actually built locally, so Hardened never silently falls back
            # to the stock dockur image. (The GUI/build paths still persist the
            # pointer; this is the belt-and-suspenders for the paths that don't.)
            from winpodx.cli.disguise import _DISGUISE_TAG, disguise_image_present

            if disguise_image_present(cfg):
                disguise_img = _DISGUISE_TAG
        if disguise_img:
            # Fail closed on a confirmed base mismatch: emitting it here is what
            # hands dockur a foreign disk and triggers a silent reinstall.
            from winpodx.core.pod.disguise import validate_disguise_image

            validate_disguise_image(cfg)
            image = disguise_img
    if cfg.pod.disguise_active and machine != "aarch64":
        blob_path = _write_disguise_smbios_blob(oem_dir)
        if blob_path:
            qemu_args = f"{qemu_args} -smbios file={blob_path}".strip()
    # All string fields that land inside a YAML double-quoted scalar
    # MUST pass through _yaml_escape — otherwise a hand-edited TOML
    # value (or a --win-version flag argument) containing ``"``, ``\n``,
    # ``\\``, or ``$`` could break out of its scalar and inject
    # arbitrary env keys into the dockur service. Defense in depth:
    # PodConfig.__post_init__ also rejects these characters, but the
    # escape here is the last line of defence on the YAML boundary.
    # Hyper-V enlightenments: dockur's default is HV=Y (the #215/#281 perf
    # tuning). The "max" disguise level drops them (HV=N) so the al-khaser /
    # Pafish Hyper-V checks pass, at a real Windows-on-KVM performance cost.
    hv = "N" if cfg.pod.disguise_max else "Y"

    # Device model (#246, max level): swap the Red Hat / virtio devices for
    # emulated ones so the guest carries no virtio (VEN_1AF4) / QXL (VEN_1B36)
    # PCI IDs or vioscsi/viostor/netkvm drivers. Empty string = dockur's virtio
    # defaults (`${VAR:=default}` treats "" as unset). Changing the disk type on
    # an existing guest is unbootable (boot controller change), so the GUI/CLI
    # gate a switch into/out of max behind a wipe-storage reinstall.
    #
    # MTU=1500 is REQUIRED with the emulated e1000 NIC: dockur appends
    # ``host_mtu=$MTU`` to the device when MTU is neither 0 nor 1500 (it
    # auto-detects the host's 65520 for user-mode net), but ``host_mtu`` is a
    # virtio-net-only property, so an e1000 with it aborts QEMU at boot
    # ("Property 'e1000.host_mtu' not found"). Pinning MTU=1500 makes dockur emit
    # a plain ``-device e1000`` (no host_mtu). Empty MTU for off/balanced keeps
    # dockur's virtio auto-MTU.
    # Network mode (#735, #770). 0.10.3 forced dockur's user-mode (passt) path
    # on rootless Podman: bridge NAT put the guest on a NAT-internal address
    # that the host's forwarded RDP port never reached, because rootlessport
    # dials the published port from INSIDE the container's netns and so takes
    # the OUTPUT chain rather than PREROUTING, which dockur's DNAT rule did not
    # cover. QEMU base >= 7.37 adds the matching OUTPUT rule, and the image
    # pinned from 0.10.5 carries it, so the force is gone and dockur picks the
    # mode again.
    #
    # ``pod.network`` remains as the escape hatch for a host the upstream fix
    # misses -- setting it to "user" restores the 0.10.3 behaviour. Already
    # sanitised to "" or "user" by PodConfig, so it is safe to interpolate.
    # USER_PORTS stays emitted unconditionally: it is the passt-fallback port
    # list, ignored under NAT by design.
    network_env = ""
    if cfg.pod.network:
        network_env = f'      NETWORK: "{cfg.pod.network}"\n'

    install_language, install_region, install_keyboard = _resolve_install_locale(cfg)

    if cfg.pod.disguise_max:
        disk_type, adapter, vga, mtu = "sata", "e1000", "std", "1500"
        # Swap dockur's default qemu-xhci (VEN_1B36, Red Hat) for nec-usb-xhci
        # (VEN_1033, NEC/Renesas) -- still a real USB3 xHCI controller, so USB3 +
        # passthrough keep working, but al-khaser's VEN_1B36* PCI check no longer
        # matches. dockur takes the controller from the USB env (run/config.sh).
        usb_env = '      USB: "nec-usb-xhci,id=xhci"\n'
    else:
        disk_type, adapter, vga, mtu = "", "", "", ""
        usb_env = ""

    extra_volumes = _extra_volumes_block(cfg)
    return template.format(
        ram=cfg.pod.ram_gb,
        cpu=cfg.pod.cpu_cores,
        container_name=_yaml_escape(cfg.pod.container_name),
        image=_yaml_escape(image),
        disk_size=_yaml_escape(_disguise_disk_size(cfg)),
        disk_rotation_env=_disk_rotation_env(cfg),
        disk_type=disk_type,
        adapter=adapter,
        mtu=mtu,
        usb_env=usb_env,
        network_env=network_env,
        vga=vga,
        hv=hv,
        rng=_rng_env(cfg),
        vm_env=_vm_env(cfg),
        user=_yaml_escape(cfg.rdp.user),
        password=_yaml_escape(password),
        home=str(Path.home()),
        win_version=_yaml_escape(cfg.pod.win_version),
        language=_yaml_escape(install_language),
        region=_yaml_escape(install_region),
        keyboard=_yaml_escape(install_keyboard),
        timezone=_yaml_escape(_resolve_timezone_for_compose(cfg)),
        rdp_port=cfg.rdp.port,
        vnc_port=cfg.pod.vnc_port,
        oem_dir=oem_mount,
        top_volumes=top_volumes,
        storage_mount=storage_mount,
        cpu_flags=_cpu_flags_for_host(cfg),
        vmx=_vmx_env_for_host(cfg),
        qemu_arguments=qemu_args,
        agent_port=AGENT_PORT,
        # dockur USER_PORTS = guest ports to forward in passt mode: fixed
        # agent + SMB, then each extra guest range member with its protocol.
        # WinPodX uses RDP drive redirection for host shares. SAMBA=N keeps
        # dockur's container-side server from claiming guest SMB port 445.
        # COMMA-separated — dockur strips spaces and concatenates digits in
        # a space-separated list ("8765 445" -> "8765445" -> bad host port).
        user_ports=",".join((str(AGENT_PORT), str(GUEST_SMB_PORT), *guest_ports)),
        smb_port=SMB_HOST_PORT,
        extra_port_lines="".join(f'      - "{forward.canonical()}"\n' for forward in extra_ports),
        device_nodes=_device_nodes_block(cfg),
        extra_volumes=extra_volumes,
        security_opt=_security_opt_block(cfg, usb_mounted=bool(extra_volumes)),
    )


def generate_password(length: int = 20) -> str:
    """Generate a cryptographically secure random password."""
    # '$' excluded: PowerShell expands it as a variable sigil in OEM scripts.
    _SPECIALS = "!@#%&*"
    alphabet = string.ascii_letters + string.digits + _SPECIALS
    pw = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(_SPECIALS),
    ]
    pw += [secrets.choice(alphabet) for _ in range(length - 4)]
    result = list(pw)
    secrets.SystemRandom().shuffle(result)
    return "".join(result)


def generate_compose(cfg: Config) -> None:
    """Generate compose.yaml for Podman/Docker backend (atomic write)."""
    compose_path = config_dir() / "compose.yaml"
    compose_path.parent.mkdir(parents=True, exist_ok=True)

    content = _build_compose_content(cfg)

    fd, tmp_path = tempfile.mkstemp(dir=compose_path.parent, prefix=".compose-", suffix=".tmp")
    fd_closed = False
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, content.encode("utf-8"))
        # fsync before rename to avoid a zero-byte file after a crash.
        os.fsync(fd)
        os.close(fd)
        fd_closed = True
        os.replace(tmp_path, str(compose_path))
    except Exception:
        if not fd_closed:
            os.close(fd)
        Path(tmp_path).unlink(missing_ok=True)
        raise


def generate_compose_to(cfg: Config, dest: Path) -> None:
    """Write compose YAML for *cfg* to *dest* (used for atomic rotation)."""
    content = _build_compose_content(cfg)
    os.chmod(dest, 0o600)
    dest.write_bytes(content.encode("utf-8"))
