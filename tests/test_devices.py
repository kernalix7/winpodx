# SPDX-License-Identifier: MIT
"""Tests for host<->guest device passthrough core (#286, core/devices.py)."""

from __future__ import annotations

import logging
import types
from pathlib import Path

import pytest

from winpodx.core import devices as D

# --- parse / format round-trip ------------------------------------------


def test_parse_entry_usb():
    dc = D.parse_entry("usb|1234:5678|Security Dongle")
    assert dc is not None
    assert dc.dtype == "usb" and dc.did == "1234:5678" and dc.label == "Security Dongle"
    assert dc.key == "usb:1234:5678"
    assert dc.to_entry() == "usb|1234:5678|Security Dongle"


def test_parse_entry_pci_with_and_without_domain():
    assert D.parse_entry("pci|0000:01:00.0|Card").did == "0000:01:00.0"
    assert D.parse_entry("pci|01:00.0|Card").did == "01:00.0"


def test_parse_entry_rejects_malformed():
    assert D.parse_entry("usb|zzzz:5678|x") is None  # bad hex
    assert D.parse_entry("usb|1234|x") is None  # missing pid
    assert D.parse_entry("bogus|1234:5678|x") is None  # bad type
    assert D.parse_entry("usb|1234:5678") is None  # missing label field
    assert D.parse_entry("pci|notaddr|x") is None


def test_parse_entries_drops_bad():
    out = D.parse_entries(["usb|1234:5678|A", "bad|x|y", "pci|01:00.0|B"])
    assert [d.key for d in out] == ["usb:1234:5678", "pci:01:00.0"]


# --- lsusb / lspci parsing ----------------------------------------------


def test_parse_lsusb_skips_root_hub_and_parses_fields():
    out = D.parse_lsusb(
        "Bus 003 Device 004: ID 1234:5678 ACME Security Dongle\n"
        "Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub\n"
    )
    assert len(out) == 1
    d = out[0]
    assert d.dtype == "usb" and d.did == "1234:5678"
    assert d.bus == "003" and d.addr == "004"
    assert "ACME" in d.label


def test_parse_lsusb_dedups_same_vidpid():
    out = D.parse_lsusb(
        "Bus 003 Device 004: ID 1234:5678 Dongle A\nBus 003 Device 007: ID 1234:5678 Dongle A\n"
    )
    assert len(out) == 1


def test_parse_lspci_class_and_iommu():
    out = D.parse_lspci(
        '0000:01:00.0 "0300" "NVIDIA" "GA104"\n0000:00:1f.2 "0106" "Intel" "SATA"\n',
        iommu_lookup=lambda a: {"0000:01:00.0": "15", "0000:00:1f.2": "7"}.get(a),
    )
    assert out[0].pci_class == "03" and out[0].iommu_group == "15"
    assert out[1].pci_class == "01" and out[1].iommu_group == "7"


def test_parse_lspci_names():
    output = chr(10).join(
        [
            (
                '0000:01:00.0 "VGA compatible controller" '
                '"Example Vendor" "Example Graphics Adapter" -r01 -p00'
            ),
            ('0000:01:00.1 "Audio device" "Example Vendor" "Example Audio Function" -r01 -p00'),
        ]
    )
    out = D.parse_lspci_names(output)

    assert out["0000:01:00.0"] == "Example Vendor Example Graphics Adapter"
    assert out["0000:01:00.1"] == "Example Vendor Example Audio Function"


def test_sort_host_devices_usb_first():
    devices = [
        D.HostDevice(
            dtype="pci",
            did="0000:01:00.0",
            label="GPU",
            pci_class="03",
            iommu_group="14",
        ),
        D.HostDevice(dtype="usb", did="1234:5678", label="Dongle"),
    ]

    out = D.sort_host_devices(devices)

    assert [d.dtype for d in out] == ["usb", "pci"]


def test_sort_host_devices_keeps_iommu_group_together():
    devices = [
        D.HostDevice(
            dtype="pci",
            did="0000:04:00.0",
            label="Network",
            pci_class="02",
            iommu_group="17",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:01:00.1",
            label="GPU Audio",
            pci_class="04",
            iommu_group="14",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:01:00.0",
            label="GPU",
            pci_class="03",
            iommu_group="14",
        ),
    ]

    out = D.sort_host_devices(devices)

    assert [d.did for d in out] == [
        "0000:01:00.0",
        "0000:01:00.1",
        "0000:04:00.0",
    ]


def test_sort_host_devices_secondary_function_does_not_promote_chipset_group():
    devices = [
        D.HostDevice(
            dtype="pci",
            did="0000:00:1f.3",
            label="PCH Audio",
            pci_class="04",
            iommu_group="13",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:00:1f.0",
            label="PCH eSPI",
            pci_class="06",
            iommu_group="13",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:04:00.0",
            label="Network",
            pci_class="02",
            iommu_group="17",
        ),
    ]

    out = D.sort_host_devices(devices)

    assert [d.did for d in out] == [
        "0000:04:00.0",
        "0000:00:1f.0",
        "0000:00:1f.3",
    ]


def test_sort_host_devices_ranks_grouped_and_ungrouped_pci_as_one_list():
    devices = [
        D.HostDevice(
            dtype="pci",
            did="0000:00:1f.3",
            label="PCH Audio",
            pci_class="04",
            iommu_group="13",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:04:00.0",
            label="Network",
            pci_class="02",
            iommu_group="17",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:01:00.0",
            label="Graphics",
            pci_class="03",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:00:1f.0",
            label="PCH Bridge",
            pci_class="06",
            iommu_group="13",
        ),
    ]

    out = D.sort_host_devices(devices)

    assert [d.did for d in out] == [
        "0000:01:00.0",
        "0000:04:00.0",
        "0000:00:1f.0",
        "0000:00:1f.3",
    ]


def test_sort_host_devices_breaks_equal_priority_unit_ties_by_pci_address():
    devices = [
        D.HostDevice(
            dtype="pci",
            did="0000:04:00.1",
            label="Network companion",
            pci_class="02",
            iommu_group="17",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:02:00.0",
            label="Ungrouped network",
            pci_class="02",
        ),
        D.HostDevice(
            dtype="pci",
            did="0000:04:00.0",
            label="Grouped network",
            pci_class="02",
            iommu_group="17",
        ),
    ]
    expected = ["0000:02:00.0", "0000:04:00.0", "0000:04:00.1"]

    for candidate in (devices, list(reversed(devices))):
        assert [d.did for d in D.sort_host_devices(candidate)] == expected


@pytest.mark.parametrize(
    ("pci_class", "name"),
    [
        ("01", "Storage"),
        ("02", "Network"),
        ("03", "Graphics"),
        ("04", "Multimedia"),
        ("06", "Bridge"),
        ("0c", "Serial bus"),
        ("11", "Signal processing"),
    ],
)
def test_pci_class_name(pci_class, name):
    assert D.pci_class_name(pci_class) == name


def test_pci_class_name_unknown():
    assert D.pci_class_name("ff") == "PCI device"
    assert D.pci_class_name("") == "PCI device"


# --- safety classifier ---------------------------------------------------


def test_classify_usb_is_safe():
    s = D.classify_safety(D.HostDevice(dtype="usb", did="1234:5678"))
    assert s.safe and s.reasons == []


@pytest.mark.parametrize(
    "cls,needle",
    [("03", "GPU"), ("01", "boot/root disk"), ("02", "uplink"), ("0c", "vfio-pci")],
)
def test_classify_pci_is_risky_with_reason(cls, needle):
    s = D.classify_safety(D.HostDevice(dtype="pci", did="01:00.0", pci_class=cls))
    assert not s.safe
    assert any(needle in r for r in s.reasons)


def test_classify_pci_notes_iommu_group():
    s = D.classify_safety(D.HostDevice(dtype="pci", did="01:00.0", pci_class="04", iommu_group="9"))
    warning = next(reason for reason in s.reasons if "IOMMU group 9" in reason)
    assert "detached from their host drivers" in warning
    assert "Only explicitly assigned devices" in warning


# --- qemu arg builders ---------------------------------------------------


def test_qemu_device_args():
    args = D.qemu_device_args(
        [D.DeviceConfig("usb", "1234:5678", "x"), D.DeviceConfig("pci", "0000:01:00.0", "y")]
    )
    assert "usb-host,vendorid=0x1234,productid=0x5678" in args
    assert "vfio-pci,host=0000:01:00.0" in args


def test_host_device_nodes(monkeypatch):
    monkeypatch.setattr(D, "_iommu_group_for", lambda addr: "14")

    assert D.host_device_nodes([D.DeviceConfig("usb", "1234:5678")]) == ["/dev/bus/usb"]
    assert D.host_device_nodes([D.DeviceConfig("pci", "01:00.0")]) == [
        "/dev/vfio/vfio",
        "/dev/vfio/14",
    ]
    assert D.host_device_nodes([]) == []


def test_host_device_nodes_deduplicates_iommu_group(monkeypatch):
    groups = {
        "0000:01:00.0": "14",
        "0000:01:00.1": "14",
        "0000:04:00.0": "17",
    }
    monkeypatch.setattr(D, "_iommu_group_for", groups.get)

    nodes = D.host_device_nodes(
        [
            D.DeviceConfig("pci", "0000:01:00.0"),
            D.DeviceConfig("pci", "0000:01:00.1"),
            D.DeviceConfig("pci", "0000:04:00.0"),
        ]
    )

    assert nodes == [
        "/dev/vfio/vfio",
        "/dev/vfio/14",
        "/dev/vfio/17",
    ]


def test_host_device_nodes_pci_without_iommu_group(monkeypatch):
    monkeypatch.setattr(D, "_iommu_group_for", lambda addr: None)

    with pytest.raises(D.PciPassthroughError, match="01:00.0"):
        D.host_device_nodes([D.DeviceConfig("pci", "01:00.0")])


@pytest.mark.parametrize("group", ["", "14a", "../vfio"])
def test_host_device_nodes_rejects_malformed_iommu_group(monkeypatch, group):
    monkeypatch.setattr(D, "_iommu_group_for", lambda addr: group)

    with pytest.raises(D.PciPassthroughError, match="IOMMU group"):
        D.host_device_nodes([D.DeviceConfig("pci", "01:00.0")])


def test_usb_qom_id_stable():
    dc = D.DeviceConfig("usb", "1234:5678")
    assert D.usb_qom_id(dc) == "winpodx-usb-12345678"


# --- live USB via dockur's QEMU monitor (HMP over `<backend> exec`) ------


def _fake_run(reply: str = "", *, rc: int = 0, stderr: str = "", captured: list | None = None):
    """Return a fake subprocess.run that records argv + yields a scripted reply."""

    def run(cmd, **kwargs):
        if captured is not None:
            captured.append(cmd)
        return types.SimpleNamespace(returncode=rc, stdout=reply, stderr=stderr)

    return run


def test_live_attach_delegates_to_usbredir(monkeypatch):
    # live_attach no longer uses `device_add usb-host` (QEMU's in-container
    # libusb is frozen — see core/usbredir). It delegates to the usbredir path.
    from winpodx.core import usbredir

    calls: list = []
    monkeypatch.setattr(usbredir, "attach", lambda be, c, dev, **_k: calls.append((be, c, dev.did)))
    D.live_attach("podman", "winpodx-windows", D.DeviceConfig("usb", "1234:5678", "Dongle"))
    assert calls == [("podman", "winpodx-windows", "1234:5678")]


def test_live_attach_propagates_usbredir_error(monkeypatch):
    from winpodx.core import usbredir

    def boom(be, c, dev, **_k):
        raise D.HmpError("usbredirect not found")

    monkeypatch.setattr(usbredir, "attach", boom)
    with pytest.raises(D.HmpError, match="usbredirect"):
        D.live_attach("podman", "winpodx-windows", D.DeviceConfig("usb", "1234:5678"))


def test_live_detach_delegates_to_usbredir(monkeypatch):
    from winpodx.core import usbredir

    calls: list = []
    monkeypatch.setattr(usbredir, "detach", lambda be, c, dev: calls.append((be, c, dev.did)))
    D.live_detach("podman", "winpodx-windows", D.DeviceConfig("usb", "1234:5678"))
    assert calls == [("podman", "winpodx-windows", "1234:5678")]


def test_live_attach_rejects_pci():
    with pytest.raises(D.HmpError, match="only supports USB"):
        D.live_attach("podman", "winpodx-windows", D.DeviceConfig("pci", "01:00.0"))


def test_hmp_command_unreachable_raises(monkeypatch):
    monkeypatch.setattr(D.subprocess, "run", _fake_run("", rc=7, stderr="connection refused"))
    with pytest.raises(D.HmpError, match="unreachable"):
        D.hmp_command("podman", "winpodx-windows", "info version")


# --- compose integration -------------------------------------------------


@pytest.fixture
def usb_bus(tmp_path, monkeypatch):
    """Redirect only the host USB directory probe to private test state."""
    bus = tmp_path / "usb-bus"
    original_is_dir = Path.is_dir

    def is_dir(path):
        return original_is_dir(bus if path == Path("/dev/bus/usb") else path)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    return bus


@pytest.mark.parametrize("backend", ["podman", "docker"])
def test_compose_with_host_usb_bus_preserves_required_devices(usb_bus, caplog, backend):
    from winpodx.core.config import Config
    from winpodx.core.pod.compose import _build_compose_content

    usb_bus.mkdir()
    cfg = Config()
    cfg.pod.backend = backend
    with caplog.at_level(logging.WARNING, logger="winpodx.core.pod.compose"):
        out = _build_compose_content(cfg)
    assert "- /dev/kvm" in out and "- /dev/net/tun" in out
    assert "- /dev/bus/usb:/dev/bus/usb" in out
    # SELinux hosts (openSUSE Tumbleweed / Fedora / RHEL) deny container_t
    # read on the usbfs nodes even with matching uid/ACL — label=disable
    # lifts that confinement (scoped to this one container). See #286.
    assert "security_opt:" in out and "- label=disable" in out
    assert "-qmp" not in out
    assert "device_cgroup_rules" not in out
    assert "usb-host" not in out  # never boot-added
    assert "qmp.sock" not in out
    assert not any("/dev/bus/usb" in record.message for record in caplog.records)


def test_compose_usb_live_off_is_clean(usb_bus, caplog):
    from winpodx.core.config import Config
    from winpodx.core.pod.compose import _build_compose_content

    c = Config()
    c.pod.usb_live = False
    c.pod.__post_init__()
    with caplog.at_level(logging.WARNING, logger="winpodx.core.pod.compose"):
        out = _build_compose_content(c)
    assert "/dev/bus/usb" not in out
    assert "-qmp" not in out
    # No device exposure -> keep full SELinux confinement on the container.
    assert "label=disable" not in out
    assert not any("/dev/bus/usb" in record.message for record in caplog.records)


@pytest.mark.parametrize("backend", ["podman", "docker"])
@pytest.mark.parametrize("bus_state", ["missing", "not-directory"])
def test_compose_without_usb_bus_warns_but_writes_vm_configuration(
    usb_bus, caplog, backend, bus_state
):
    from winpodx.core.config import Config
    from winpodx.core.pod.compose import generate_compose
    from winpodx.utils.paths import config_dir

    if bus_state == "not-directory":
        usb_bus.touch()
    cfg = Config()
    cfg.pod.backend = backend
    with caplog.at_level(logging.WARNING, logger="winpodx.core.pod.compose"):
        generate_compose(cfg)
    out = (config_dir() / "compose.yaml").read_text()
    assert "/dev/bus/usb" not in out
    assert "label=disable" not in out
    assert "- /dev/kvm" in out and "- /dev/net/tun" in out
    assert ":/storage:Z" in out and ":/oem:Z" in out
    assert "127.0.0.1:3390:3389/tcp" in out
    assert cfg.pod.usb_live is True
    usb_warnings = [record for record in caplog.records if "/dev/bus/usb" in record.message]
    assert len(usb_warnings) == 1
    assert usb_warnings[0].levelno == logging.WARNING


def test_compose_pci_boot_adds_vfio_usb_stays_live(monkeypatch, usb_bus):
    from winpodx.core.config import Config
    from winpodx.core.pod.compose import _build_compose_content

    monkeypatch.setattr(D, "_iommu_group_for", lambda addr: "14")
    usb_bus.mkdir()

    c = Config()
    c.pod.usb_live = True
    c.pod.devices = ["usb|1234:5678|Dongle", "pci|0000:01:00.0|Card"]
    c.pod.__post_init__()
    out = _build_compose_content(c)
    # PCI is boot-added (can't hot-plug into a container QEMU).
    assert "- /dev/vfio/vfio" in out
    assert "- /dev/vfio/14" in out
    assert "vfio-pci,host=0000:01:00.0" in out
    # USB stays live-only even when assigned — never boot-added; the USB bus
    # bind is present (live attach reuses dockur's monitor, no custom -qmp).
    assert "usb-host" not in out
    assert "- /dev/bus/usb:/dev/bus/usb" in out
    assert "-qmp" not in out
    # PCI (vfio) also needs the SELinux lift to open /dev/vfio.
    assert "- label=disable" in out


@pytest.mark.parametrize("usb_live", [False, True], ids=["disabled", "bus-missing"])
def test_compose_pci_without_usb_bus_still_lifts_selinux(monkeypatch, usb_bus, usb_live):
    # An absent or disabled USB bus must not remove PCI's required SELinux policy.
    from winpodx.core.config import Config
    from winpodx.core.pod.compose import _build_compose_content

    monkeypatch.setattr(D, "_iommu_group_for", lambda addr: "14")

    c = Config()
    c.pod.usb_live = usb_live
    c.pod.devices = ["pci|0000:01:00.0|Card"]
    c.pod.__post_init__()
    out = _build_compose_content(c)
    assert "- /dev/bus/usb" not in out  # usb off
    assert "- label=disable" in out  # but PCI still needs the lift


def test_compose_pci_without_iommu_group_fails_closed(monkeypatch):
    from winpodx.core.config import Config
    from winpodx.core.pod.compose import _build_compose_content

    monkeypatch.setattr(D, "_iommu_group_for", lambda addr: None)
    c = Config()
    c.pod.devices = ["pci|0000:01:00.0|Card"]
    c.pod.__post_init__()

    with pytest.raises(D.PciPassthroughError, match="0000:01:00.0"):
        _build_compose_content(c)


def test_assign_device_persists_and_dedups(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.core.config import Config

    cfg = Config()
    dc = D.DeviceConfig("usb", "1234:5678", "ACME Dongle")
    assert D.assign_device(cfg, dc) is True
    assert cfg.pod.devices == ["usb|1234:5678|ACME Dongle"]
    # idempotent: same key -> no-op even with a different label
    assert D.assign_device(cfg, D.DeviceConfig("usb", "1234:5678", "other")) is False
    assert cfg.pod.devices == ["usb|1234:5678|ACME Dongle"]
    # persisted to disk
    assert "usb|1234:5678" in Config.path().read_text()


def test_unassign_device_removes_by_key(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.core.config import Config

    cfg = Config()
    D.assign_device(cfg, D.DeviceConfig("usb", "1234:5678", "ACME Dongle"))
    # matches by key, ignores label
    assert D.unassign_device(cfg, D.DeviceConfig("usb", "1234:5678", "different")) is True
    assert cfg.pod.devices == []
    # second call is a no-op
    assert D.unassign_device(cfg, D.DeviceConfig("usb", "1234:5678")) is False
