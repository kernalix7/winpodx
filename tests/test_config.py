# SPDX-License-Identifier: MIT
"""Tests for configuration management."""

from winpodx.core.config import Config, PodConfig, RDPConfig
from winpodx.utils.compat import parse_winapps_conf


def test_config_default_image_uses_ghcr_on_x86_64(monkeypatch):
    import winpodx.core.config as config_module

    monkeypatch.setattr(config_module.platform, "machine", lambda: "x86_64")

    assert Config().pod.image == (
        "ghcr.io/dockur/windows@sha256:"
        "59f8bed19cfd49cf1701debe34f9df6311e61a4e2ae68aa9f41206e2184e31cc"
    )


def test_config_default_image_uses_ghcr_on_aarch64(monkeypatch):
    import winpodx.core.config as config_module

    monkeypatch.setattr(config_module.platform, "machine", lambda: "aarch64")

    assert Config().pod.image == (
        "ghcr.io/dockur/windows-arm@sha256:"
        "3ee04afa6011bfd27d407ab25d54f1b1f37f412927a4145cbca3fc28fd5f9c7a"
    )


def test_config_defaults():
    cfg = Config()
    assert cfg.rdp.ip == "127.0.0.1"
    assert cfg.rdp.port == 3390
    assert cfg.rdp.scale == 100
    assert cfg.pod.backend == "podman"
    # auto_start is opt-in (off by default); `winpodx autostart on` flips it.
    assert cfg.pod.auto_start is False


def test_rdp_config_port_clamping():
    rdp = RDPConfig(port=0)
    assert rdp.port == 1
    rdp = RDPConfig(port=99999)
    assert rdp.port == 65535


def test_rdp_config_scale_clamping():
    rdp = RDPConfig(scale=50)
    assert rdp.scale == 100
    rdp = RDPConfig(scale=9999)
    assert rdp.scale == 500


def test_rdp_config_freerdp_source_default_is_auto():
    assert RDPConfig().freerdp_source == "auto"


def test_rdp_config_freerdp_source_accepts_valid():
    assert RDPConfig(freerdp_source="native").freerdp_source == "native"
    assert RDPConfig(freerdp_source="flatpak").freerdp_source == "flatpak"


def test_rdp_config_freerdp_source_invalid_falls_back_to_auto():
    assert RDPConfig(freerdp_source="bogus").freerdp_source == "auto"


def test_rdp_config_multimon_default_is_span():
    assert RDPConfig().multimon == "span"


def test_rdp_config_multimon_accepts_valid():
    assert RDPConfig(multimon="off").multimon == "off"
    assert RDPConfig(multimon="multimon").multimon == "multimon"


def test_rdp_config_multimon_invalid_falls_back_to_span():
    assert RDPConfig(multimon="bogus").multimon == "span"


def test_rdp_config_media_drive_enabled_defaults_true():
    assert RDPConfig().media_drive_enabled is True


def test_pod_config_devices_default_empty():
    from winpodx.core.config import PodConfig

    assert PodConfig().devices == []


def test_pod_config_devices_validates_and_normalizes():
    from winpodx.core.config import PodConfig

    pc = PodConfig(
        devices=[
            "usb|1234:5678|Security Dongle",
            "USB|ABCD:EF01|Upper",  # type + hex normalised to lower
            "pci|0000:01:00.0|Card",
            "bogus|x|y",  # dropped: bad type
            "usb|zz:5678|bad",  # dropped: bad hex
            "usb|1234:5678|dup",  # dropped: duplicate of first (key match)
        ]
    )
    assert pc.devices == [
        "usb|1234:5678|Security Dongle",
        "usb|abcd:ef01|Upper",
        "pci|0000:01:00.0|Card",
    ]


def test_pod_config_devices_sanitizes_label():
    from winpodx.core.config import PodConfig

    # Label with a YAML-dangerous char + a pipe + control char is scrubbed.
    pc = PodConfig(devices=['usb|1234:5678|ev"il\x07|x'])
    assert pc.devices == ["usb|1234:5678|evilx"]


def test_pod_config_devices_non_list_coerced():
    from winpodx.core.config import PodConfig

    pc = PodConfig(devices="not a list")  # type: ignore[arg-type]
    assert pc.devices == []


def test_desktop_config_full_app_scan_defaults_false():
    # #581: default is Start-Menu-only discovery; the legacy full 5-source scan
    # is opt-in.
    from winpodx.core.config import DesktopConfig

    assert DesktopConfig().full_app_scan is False


def test_desktop_config_full_app_scan_coerced():
    from winpodx.core.config import DesktopConfig

    assert DesktopConfig(full_app_scan="yes").full_app_scan is True  # type: ignore[arg-type]
    assert DesktopConfig(full_app_scan=1).full_app_scan is True  # type: ignore[arg-type]
    assert DesktopConfig(full_app_scan=0).full_app_scan is False  # type: ignore[arg-type]


def test_desktop_config_full_app_scan_round_trips(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.core.config import Config

    cfg = Config()
    cfg.desktop.full_app_scan = True
    cfg.save()
    assert Config.load().desktop.full_app_scan is True


def test_desktop_config_mime_icons_defaults_off_and_round_trips(tmp_path, monkeypatch):
    from winpodx.core.config import Config, DesktopConfig

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert DesktopConfig().mime_icons is False
    assert DesktopConfig(mime_icons="false").mime_icons is False  # type: ignore[arg-type]
    cfg = Config()
    cfg.desktop.mime_icons = True
    cfg.save()
    assert Config.load().desktop.mime_icons is True


def test_disabling_mime_icons_removes_overrides(monkeypatch):
    from winpodx.cli.config_cmd import _set
    from winpodx.core.config import Config
    from winpodx.desktop import mime_icons

    cleanup = []
    monkeypatch.setattr(mime_icons, "remove_mime_icons", lambda: cleanup.append(True))
    _set("desktop.mime_icons", "true")
    assert Config.load().desktop.mime_icons is True
    assert not cleanup
    _set("desktop.mime_icons", "false")
    assert Config.load().desktop.mime_icons is False
    assert cleanup == [True]


def test_pod_config_usb_live_defaults_true():
    # Core feature, default ON: binds the host USB bus so live attach works via
    # dockur's own monitor (no crashing custom QMP socket / cgroup rule).
    from winpodx.core.config import PodConfig

    assert PodConfig().usb_live is True


def test_pod_config_usb_live_non_bool_coerced():
    from winpodx.core.config import PodConfig

    assert PodConfig(usb_live="nope").usb_live is True  # type: ignore[arg-type]
    assert PodConfig(usb_live=False).usb_live is False


def test_migrate_drops_recovery_era_usb_live_false(tmp_path, monkeypatch):
    # A pre-schema-2 config with the recovery-era `usb_live = false` is
    # migrated to the (now boot-safe) default-on automatically on load — the
    # user shouldn't have to flip it back by hand after upgrade.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = Config.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("schema_version = 1\n\n[pod]\nusb_live = false\n", encoding="utf-8")
    assert Config.load().pod.usb_live is True


def test_migrate_keeps_explicit_usb_live_false_at_current_schema(tmp_path, monkeypatch):
    # At the current schema, an explicit usb_live=false is a real choice — kept.
    from winpodx.core.config import SCHEMA_VERSION

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = Config.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"schema_version = {SCHEMA_VERSION}\n\n[pod]\nusb_live = false\n", encoding="utf-8"
    )
    assert Config.load().pod.usb_live is False


def test_pod_config_backend_validation():
    pod = PodConfig(backend="invalid")
    assert pod.backend == "podman"
    pod = PodConfig(backend="docker")
    assert pod.backend == "docker"


def test_pod_config_resource_clamping():
    pod = PodConfig(cpu_cores=-1, ram_gb=0)
    assert pod.cpu_cores == 1
    assert pod.ram_gb == 1
    pod = PodConfig(cpu_cores=999, ram_gb=9999)
    assert pod.cpu_cores == 128
    assert pod.ram_gb == 512


def test_pod_config_idle_timeout_clamping():
    pod = PodConfig(idle_timeout=-100)
    assert pod.idle_timeout == 0


def test_pod_config_win_version_known_values():
    # Win10+ family — round-trip untouched without triggering the warning.
    for v in ("11", "10", "ltsc11", "ltsc10", "iot11", "tiny11", "tiny10", "2022", "2016"):
        assert PodConfig(win_version=v).win_version == v


def test_pod_config_win_version_pre_win10_warns_but_passes_through(caplog):
    # Pre-Win10 editions are off the known list but still accepted with a
    # warning so users on bleeding-edge dockur builds aren't blocked.
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="winpodx.core.config"):
        pod = PodConfig(win_version="xp")
    assert pod.win_version == "xp"
    assert any("not in WinPodX's known list" in r.message for r in caplog.records)


def test_pod_config_win_version_normalises_case_and_whitespace():
    assert PodConfig(win_version="  LTSC11  ").win_version == "ltsc11"


def test_pod_config_win_version_empty_falls_back_to_default():
    assert PodConfig(win_version="").win_version == "11"
    assert PodConfig(win_version="   ").win_version == "11"


def test_pod_config_win_version_unknown_passes_through_with_warning(caplog):
    # Bleeding-edge dockur values aren't blocked — just warned.
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="winpodx.core.config"):
        pod = PodConfig(win_version="future-edition")
    assert pod.win_version == "future-edition"
    assert any("not in WinPodX's known list" in r.message for r in caplog.records)


def test_pod_config_tuning_profile_default_is_auto():
    assert PodConfig().tuning_profile == "auto"


def test_pod_config_tuning_profile_accepts_valid_values():
    for v in ("auto", "safe", "off", "manual"):
        assert PodConfig(tuning_profile=v).tuning_profile == v


def test_pod_config_tuning_profile_normalises_case_and_whitespace():
    assert PodConfig(tuning_profile="  SAFE  ").tuning_profile == "safe"


def test_pod_config_tuning_profile_unknown_coerces_to_auto(caplog):
    """A typo (`automatic` instead of `auto`) must not silently disable
    all tunings — it should fall back to the safe default with a warning."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="winpodx.core.config"):
        pod = PodConfig(tuning_profile="automatic")
    assert pod.tuning_profile == "auto"
    assert any("tuning_profile" in r.message for r in caplog.records)


def test_pod_config_timezone_default_is_empty():
    """Empty default -> compose-time host autodetect (#254)."""
    assert PodConfig().timezone == ""


def test_pod_config_timezone_accepts_iana_name():
    assert PodConfig(timezone="Asia/Seoul").timezone == "Asia/Seoul"


def test_pod_config_timezone_accepts_windows_id():
    assert PodConfig(timezone="Korea Standard Time").timezone == "Korea Standard Time"


def test_pod_config_timezone_strips_whitespace():
    assert PodConfig(timezone="  Asia/Seoul  ").timezone == "Asia/Seoul"


def test_pod_config_timezone_dangerous_chars_coerce_to_empty(caplog):
    """YAML-injection-class characters in the timezone string must coerce
    to autodetect rather than reach the compose template."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="winpodx.core.config"):
        pod = PodConfig(timezone='Asia/Seoul"; rm -rf /')
    assert pod.timezone == ""
    assert any("timezone" in r.message for r in caplog.records)


def test_config_save_load_timezone_roundtrip(tmp_path, monkeypatch):
    """#254 save()-missing-field regression: cfg.pod.timezone (and the
    other 4 locale / tuning fields previously omitted) must survive a
    save/load roundtrip."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    cfg = Config()
    cfg.pod.timezone = "Asia/Seoul"
    cfg.pod.language = "Korean"
    cfg.pod.region = "ko-KR"
    cfg.pod.keyboard = "ko-KR"
    cfg.pod.tuning_profile = "safe"
    cfg.save()

    reloaded = Config.load()
    assert reloaded.pod.timezone == "Asia/Seoul"
    assert reloaded.pod.language == "Korean"
    assert reloaded.pod.region == "ko-KR"
    assert reloaded.pod.keyboard == "ko-KR"
    assert reloaded.pod.tuning_profile == "safe"


def test_config_save_load(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    cfg = Config()
    cfg.rdp.user = "testuser"
    cfg.rdp.ip = "192.168.1.100"
    cfg.pod.backend = "docker"
    cfg.save()

    loaded = Config.load()
    assert loaded.rdp.user == "testuser"
    assert loaded.rdp.ip == "192.168.1.100"
    assert loaded.pod.backend == "docker"


def test_config_save_load_preserves_explicit_image(tmp_path, monkeypatch):
    import winpodx.core.config as config_module

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(config_module.platform, "machine", lambda: "aarch64")
    explicit_image = "docker.io/dockurr/windows@sha256:user-selected"

    cfg = Config()
    cfg.pod.image = explicit_image
    cfg.save()

    assert Config.load().pod.image == explicit_image


def test_pod_config_ssd_keeps_explicit_false():
    pod = PodConfig(ssd=False)

    assert pod.ssd is False
    pod.__post_init__()
    assert pod.ssd is False


def test_config_save_load_ssd_tri_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = Config()

    cfg.save()
    assert cfg.pod.ssd is None
    assert Config.load().pod.ssd is None
    assert "ssd =" not in Config.path().read_text(encoding="utf-8")

    cfg.pod.ssd = False
    cfg.save()
    assert "ssd = false" in Config.path().read_text(encoding="utf-8")
    assert Config.load().pod.ssd is False

    cfg.pod.ssd = True
    cfg.save()
    assert Config.load().pod.ssd is True


def test_extra_ports_default_empty_and_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = Config()
    assert cfg.pod.extra_ports == []
    cfg.pod.extra_ports = ["0.0.0.0:27015:27015/udp", "25000/tcp"]
    cfg.pod.__post_init__()
    cfg.save()

    assert Config.load().pod.extra_ports == [
        "127.0.0.1:25000:25000/tcp",
        "0.0.0.0:27015:27015/udp",
    ]


def test_invalid_extra_ports_in_hand_edited_config_are_dropped(tmp_path, monkeypatch):
    from winpodx.core.config import SCHEMA_VERSION

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = Config.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'schema_version = {SCHEMA_VERSION}\n[pod]\nextra_ports = ["0.0.0.0:1:1/tcp"]\n',
        encoding="utf-8",
    )

    assert Config.load().pod.extra_ports == []


def test_config_load_rejects_extra_port_colliding_with_custom_rdp_port(tmp_path, monkeypatch):
    from winpodx.core.config import SCHEMA_VERSION

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = Config.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"schema_version = {SCHEMA_VERSION}\n[rdp]\nport = 25000\n"
        '[pod]\nextra_ports = ["25000:30000/tcp"]\n',
        encoding="utf-8",
    )

    cfg = Config.load()
    assert cfg.rdp.port == 25000
    assert cfg.pod.extra_ports == []


def test_config_load_libvirt_backend_migrates_to_podman(tmp_path, monkeypatch):
    # libvirt was dropped in 0.6.0 — an existing config with backend=libvirt
    # falls back to podman on load (with a warning).
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = Config.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[pod]\nbackend = "libvirt"\n', encoding="utf-8")
    assert Config.load().pod.backend == "podman"


def test_config_load_revalidates_loaded_values(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    path = Config.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[rdp]\n"
        "port = 99999\n"
        "scale = 50\n"
        "dpi = 9999\n"
        "password_max_age = -1\n"
        "\n[pod]\n"
        'backend = "bad"\n'
        "cpu_cores = -10\n"
        "ram_gb = 9999\n"
        'container_name = "../bad"\n',
        encoding="utf-8",
    )

    loaded = Config.load()

    assert loaded.rdp.port == 65535
    assert loaded.rdp.scale == 100
    assert loaded.rdp.dpi == 500
    assert loaded.rdp.password_max_age == 0
    assert loaded.pod.backend == "podman"
    assert loaded.pod.cpu_cores == 1
    assert loaded.pod.ram_gb == 512
    assert loaded.pod.container_name == "winpodx-windows"


def test_logging_config_defaults_to_info():
    from winpodx.core.config import LoggingConfig

    cfg = LoggingConfig()
    assert cfg.level == "INFO"
    assert cfg.numeric_level() == 20  # logging.INFO == 20


def test_logging_config_normalises_case_and_whitespace():
    from winpodx.core.config import LoggingConfig

    assert LoggingConfig(level="  debug  ").level == "DEBUG"
    assert LoggingConfig(level="Warning").level == "WARNING"


def test_logging_config_unknown_falls_back_to_info():
    from winpodx.core.config import LoggingConfig

    assert LoggingConfig(level="VERBOSE").level == "INFO"
    assert LoggingConfig(level="").level == "INFO"
    assert LoggingConfig(level=None).level == "INFO"


def test_logging_config_numeric_level():
    import logging as _logging

    from winpodx.core.config import LoggingConfig

    assert LoggingConfig(level="DEBUG").numeric_level() == _logging.DEBUG
    assert LoggingConfig(level="ERROR").numeric_level() == _logging.ERROR
    assert LoggingConfig(level="CRITICAL").numeric_level() == _logging.CRITICAL


def test_logging_config_raw_collapses_to_debug_for_python_logger():
    """RAW is a winpodx-only meta-level: it pins the Python logger to
    DEBUG AND turns on a parallel pod-log tail in the GUI Terminal.
    For ``numeric_level()`` (which is consumed by ``logging.setLevel``)
    it has to map to ``logging.DEBUG``."""
    import logging as _logging

    from winpodx.core.config import LoggingConfig

    cfg = LoggingConfig(level="RAW")
    assert cfg.level == "RAW"
    assert cfg.numeric_level() == _logging.DEBUG
    assert cfg.is_raw() is True


def test_logging_config_is_raw_false_for_standard_levels():
    from winpodx.core.config import LoggingConfig

    for level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        assert LoggingConfig(level=level).is_raw() is False


# --- v0.5.1 security review: YAML-injection reject on PodConfig fields ---


def test_pod_config_win_version_rejects_yaml_quote(caplog):
    """A hand-edited TOML with ``win_version`` containing ``"`` (which
    would break out of the compose YAML's double-quoted ``VERSION:``
    scalar) must be coerced back to ``"11"`` with a WARN log."""
    import logging as _logging

    with caplog.at_level(_logging.WARNING, logger="winpodx.core.config"):
        pod = PodConfig(win_version='11"\nEVIL: "x')
    assert pod.win_version == "11"
    assert any("characters reserved by YAML / shell" in r.message for r in caplog.records)


def test_pod_config_win_version_rejects_each_dangerous_char():
    """Every character in ``_DANGEROUS_YAML_CHARS`` must trip the reject."""
    for ch in ('"', "\\", "\n", "\r", "$", "`"):
        bad = f"11{ch}EVIL"
        assert PodConfig(win_version=bad).win_version == "11", f"char {ch!r} did not trigger reject"


def test_pod_config_win_version_clean_values_unchanged():
    """Regression guard: ordinary curated values round-trip untouched
    after the dangerous-char filter was added."""
    for clean in ("ltsc11", "iot11", "tiny11", "2022", "11"):
        assert PodConfig(win_version=clean).win_version == clean


def test_pod_config_disk_size_accepts_valid():
    """``disk_size`` regex accepts dockur's expected shapes."""
    for valid in ("64G", "128G", "2T", "512M", "1K", "99999G", "64g", "128t"):
        assert PodConfig(disk_size=valid).disk_size == valid


def test_pod_config_disk_size_rejects_invalid():
    """``disk_size`` regex rejects anything not matching ``[1-9]\\d{0,4}[KMGTkmgt]?``
    — coerces to default ``"64G"``. Covers empty / numeric-only / unit-only /
    YAML-injection / shell-injection / size-overflow shapes."""
    for invalid in (
        "",
        "0G",  # leading zero blocked by regex
        "abc",
        "Gx",
        "${x}G",
        "64; rm -rf /",
        '64G"\nEVIL: "x',
        "100000G",  # 6 digits — over the 5-digit cap
    ):
        assert PodConfig(disk_size=invalid).disk_size == "64G", (
            f"disk_size={invalid!r} should have been coerced to default"
        )


def test_logging_config_round_trip(tmp_path, monkeypatch):
    """``cfg.logging.level`` survives save / load via the new ``[logging]``
    TOML section."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    from winpodx.core.config import Config

    cfg = Config()
    cfg.logging.level = "DEBUG"
    cfg.save()

    loaded = Config.load()
    assert loaded.logging.level == "DEBUG"


def test_apply_bool_coercion_from_string():
    from winpodx.core.config import _apply

    pod = PodConfig()
    _apply(pod, {"auto_start": "false"})
    assert pod.auto_start is False

    _apply(pod, {"auto_start": "true"})
    assert pod.auto_start is True

    _apply(pod, {"auto_start": "0"})
    assert pod.auto_start is False

    _apply(pod, {"auto_start": "yes"})
    assert pod.auto_start is True

    _apply(pod, {"auto_start": "no"})
    assert pod.auto_start is False


def test_pod_config_boot_timeout_defaults_and_clamping():
    assert PodConfig().boot_timeout == 300
    assert PodConfig(boot_timeout=10).boot_timeout == 30
    assert PodConfig(boot_timeout=99999).boot_timeout == 3600
    assert PodConfig(boot_timeout=600).boot_timeout == 600


def test_pod_config_container_name_default_and_persist(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    cfg = Config()
    assert cfg.pod.container_name == "winpodx-windows"

    cfg.pod.container_name = "custom-win-pod"
    cfg.save()

    loaded = Config.load()
    assert loaded.pod.container_name == "custom-win-pod"


def test_pod_config_container_name_empty_fallback():
    pod = PodConfig(container_name="")
    assert pod.container_name == "winpodx-windows"


def test_config_save_calls_fsync(tmp_path, monkeypatch):
    # save() must fsync the tmp file before rename.
    import os

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    fsynced_fds: list[int] = []
    real_fsync = os.fsync

    def tracking_fsync(fd: int) -> None:
        fsynced_fds.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", tracking_fsync)

    cfg = Config()
    cfg.rdp.user = "syncuser"
    cfg.save()

    assert len(fsynced_fds) >= 1
    path = Config.path()
    assert path.exists()
    assert path.stat().st_size > 0


def test_config_save_load_media_drive_disabled_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    cfg = Config()
    cfg.rdp.media_drive_enabled = False
    cfg.save()

    loaded = Config.load()
    assert loaded.rdp.media_drive_enabled is False


def test_parse_winapps_conf(tmp_path):
    conf = tmp_path / "winapps.conf"
    conf.write_text(
        'RDP_USER="myuser"\n'
        'RDP_PASS="mypass"\n'
        'RDP_IP="10.0.0.5"\n'
        'WAFLAVOR="libvirt"\n'
        'RDP_SCALE="140"\n'
    )

    vals = parse_winapps_conf(conf)
    assert vals["RDP_USER"] == "myuser"
    assert vals["RDP_PASS"] == "mypass"
    assert vals["RDP_IP"] == "10.0.0.5"
    assert vals["WAFLAVOR"] == "libvirt"
    assert vals["RDP_SCALE"] == "140"


# --- v0.1.8: pod.max_sessions + memory budget helpers ---


def test_pod_config_max_sessions_default():
    # v0.2.1: bumped from 10 to 25.
    assert PodConfig().max_sessions == 25


def test_pod_config_max_sessions_clamping():
    assert PodConfig(max_sessions=0).max_sessions == 1
    assert PodConfig(max_sessions=-5).max_sessions == 1
    assert PodConfig(max_sessions=200).max_sessions == 50


def test_pod_config_max_sessions_roundtrip(tmp_path, monkeypatch):
    from winpodx.core.config import Config
    from winpodx.utils import paths as pmod

    monkeypatch.setattr(pmod, "config_dir", lambda: tmp_path)
    cfg = Config()
    cfg.pod.max_sessions = 25
    cfg.save()
    loaded = Config.load()
    assert loaded.pod.max_sessions == 25


def test_estimate_session_memory_shape():
    from winpodx.core.config import estimate_session_memory

    assert estimate_session_memory(1) == 2.1
    assert estimate_session_memory(10) == 3.0
    assert estimate_session_memory(30) == 5.0
    assert estimate_session_memory(50) == 7.0


def test_check_session_budget_silent_on_default():
    """Default config (25 sessions, 6 GB) must NOT produce a warning.

    v0.2.1: defaults bumped 10/4 -> 25/6 so a real-world setup with
    Office + Teams + Edge + a couple side apps fits without warning.
    """
    from winpodx.core.config import Config, check_session_budget

    cfg = Config()
    assert cfg.pod.max_sessions == 25
    assert cfg.pod.ram_gb == 6
    assert check_session_budget(cfg) is None


def test_check_session_budget_silent_when_ram_sufficient():
    from winpodx.core.config import Config, check_session_budget

    cfg = Config()
    cfg.pod.max_sessions = 30
    cfg.pod.ram_gb = 8
    assert check_session_budget(cfg) is None


def test_check_session_budget_warns_when_over_subscribed():
    from winpodx.core.config import Config, check_session_budget

    cfg = Config()
    cfg.pod.max_sessions = 30
    cfg.pod.ram_gb = 4
    msg = check_session_budget(cfg)
    assert msg is not None
    assert "30" in msg
    assert "ram_gb" in msg
    assert "4" in msg


def test_check_session_budget_recommends_sufficient_ram():
    """The recommended ram_gb must actually be large enough to silence the warning."""
    from winpodx.core.config import Config, check_session_budget

    cfg = Config()
    cfg.pod.max_sessions = 50
    cfg.pod.ram_gb = 4
    msg = check_session_budget(cfg)
    assert msg is not None
    # Extract recommended value from the message and confirm it clears.
    import re

    match = re.search(r"raising pod\.ram_gb to at least (\d+)", msg)
    assert match, f"no recommendation in: {msg}"
    rec = int(match.group(1))
    cfg.pod.ram_gb = rec
    assert check_session_budget(cfg) is None, f"recommended ram_gb={rec} should silence the warning"


# --- storage_path validation (Security review hardening) ---


class TestStoragePathValidation:
    """`PodConfig.__post_init__` rejects unsafe storage_path values.

    The denylist + allowlist exists so a hand-edited TOML can't get
    `chattr +C /etc` or `rsync -aS ... /` past validation.
    """

    def _cfg(self, raw):
        from winpodx.core.config import PodConfig

        cfg = PodConfig()
        cfg.storage_path = raw
        cfg.__post_init__()
        return cfg.storage_path

    def test_empty_string_passes_through(self):
        assert self._cfg("") == ""

    def test_whitespace_becomes_empty(self):
        assert self._cfg("   ") == ""

    def test_non_string_becomes_empty(self):
        assert self._cfg(123) == ""
        assert self._cfg(None) == ""

    def test_relative_path_rejected(self):
        assert self._cfg("./storage") == ""
        assert self._cfg("storage") == ""
        assert self._cfg("../foo") == ""

    def test_system_root_rejected(self):
        assert self._cfg("/") == ""
        assert self._cfg("/etc") == ""
        assert self._cfg("/etc/shadow") == ""
        assert self._cfg("/usr/local/bin") == ""
        assert self._cfg("/var/lib/anything-not-winpodx") == ""
        assert self._cfg("/proc/1") == ""
        assert self._cfg("/sys") == ""
        assert self._cfg("/dev/null") == ""

    def test_yaml_breaking_chars_rejected(self):
        for bad in (
            "/home/u/path\nfoo",
            "/home/u/path\rfoo",
            '/home/u/x"foo',
            "/home/u/x'foo",
            "/home/u/${HOME}",
            "/home/u/`whoami`",
            "/home/u/{a}",
        ):
            assert self._cfg(bad) == "", f"{bad!r} should have been rejected"

    def test_user_home_subdirectory_accepted(self, tmp_path, monkeypatch):
        # Path.home() reads $HOME; redirect via monkeypatch so the
        # accepted-prefix check matches our tmp_path.
        monkeypatch.setenv("HOME", str(tmp_path))
        accepted = str(tmp_path / "winpodx-storage")
        assert self._cfg(accepted) == accepted

    def test_tilde_expansion_subdirectory_accepted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        # Original (unexpanded) string should round-trip; resolution is
        # only used for the safety check.
        assert self._cfg("~/.local/share/winpodx/storage") == "~/.local/share/winpodx/storage"

    def test_var_lib_winpodx_accepted(self):
        assert self._cfg("/var/lib/winpodx/storage") == "/var/lib/winpodx/storage"

    def test_tmp_subpath_accepted_for_tests(self):
        # Used by pytest fixtures (tmp_path under /tmp/pytest-of-*).
        assert self._cfg("/tmp/winpodx-test/storage") == "/tmp/winpodx-test/storage"


# --- home_share validation (#758) ---


class TestHomeShareValidation:
    """`PodConfig.__post_init__` sanitises pod.home_share (#758).

    Empty = share the whole $HOME (default). A set value must be an absolute
    path outside the system-root denylist; unlike storage_path there is no
    allowlist (the share may live anywhere the user can read, e.g. /data).
    """

    def _cfg(self, raw):
        from winpodx.core.config import PodConfig

        cfg = PodConfig()
        cfg.home_share = raw
        cfg.__post_init__()
        return cfg.home_share

    def test_default_is_empty(self):
        from winpodx.core.config import PodConfig

        assert PodConfig().home_share == ""

    def test_empty_string_passes_through(self):
        assert self._cfg("") == ""

    def test_whitespace_becomes_empty(self):
        assert self._cfg("   ") == ""

    def test_non_string_becomes_empty(self):
        assert self._cfg(123) == ""
        assert self._cfg(None) == ""

    def test_relative_path_rejected(self):
        assert self._cfg("./share") == ""
        assert self._cfg("share") == ""
        assert self._cfg("../foo") == ""

    def test_system_root_rejected(self):
        assert self._cfg("/") == ""
        assert self._cfg("/etc") == ""
        assert self._cfg("/etc/ssh") == ""
        assert self._cfg("/usr/local") == ""
        assert self._cfg("/var") == ""
        assert self._cfg("/proc/1") == ""
        assert self._cfg("/dev/null") == ""
        assert self._cfg("/root") == ""

    def test_yaml_breaking_chars_rejected(self):
        for bad in (
            "/home/u/share\nfoo",
            '/home/u/x"foo',
            "/home/u/${HOME}",
            "/home/u/`whoami`",
            "/home/u/{a}",
        ):
            assert self._cfg(bad) == "", f"{bad!r} should have been rejected"

    def test_absolute_path_outside_home_accepted(self):
        # The whole point of #758: a share may live anywhere readable, so an
        # arbitrary non-system absolute path (no allowlist) round-trips.
        assert self._cfg("/data/windows-share") == "/data/windows-share"
        assert self._cfg("/mnt/share") == "/mnt/share"

    def test_home_subdirectory_accepted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        accepted = str(tmp_path / "WinShare")
        assert self._cfg(accepted) == accepted

    def test_tilde_kept_unexpanded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        # Original (unexpanded) string round-trips; expansion is only used for
        # the safety check and happens at use time.
        assert self._cfg("~/WinShare") == "~/WinShare"


def test_config_save_load_home_share_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))

    cfg = Config()
    share = str(tmp_path / "WinShare")
    cfg.pod.home_share = share
    cfg.save()

    loaded = Config.load()
    assert loaded.pod.home_share == share


def test_cli_config_routes_commands(monkeypatch):
    import argparse

    from winpodx.cli import config_cmd as cli

    calls = []
    monkeypatch.setattr(cli, "_show", lambda: calls.append(("show",)))
    monkeypatch.setattr(cli, "_set", lambda *a, **k: calls.append(("set", *a, k)))
    monkeypatch.setattr(cli, "_import_config", lambda: calls.append(("import",)))

    cli.handle_config(argparse.Namespace(config_command="show"))
    cli.handle_config(
        argparse.Namespace(config_command="set", key="pod.ram_gb", value="8", auto=False)
    )
    cli.handle_config(argparse.Namespace(config_command="import"))

    assert calls == [
        ("show",),
        ("set", "pod.ram_gb", "8", {"auto": False}),
        ("import",),
    ]


def test_cli_config_unknown_command_exits(capsys):
    import argparse

    import pytest

    from winpodx.cli import config_cmd as cli

    with pytest.raises(SystemExit) as exc:
        cli.handle_config(argparse.Namespace(config_command="bogus"))
    assert exc.value.code == 1
    assert "Usage: winpodx config" in capsys.readouterr().out


def test_cli_config_show_masks_password_and_warns(monkeypatch, capsys):
    from winpodx.cli import config_cmd as cli
    from winpodx.core import config as config_mod

    cfg = Config()
    cfg.rdp.user = "alice"
    cfg.rdp.password = "secret"
    cfg.rdp.askpass = ""
    cfg.rdp.domain = ""
    cfg.desktop.mime_associations = True
    cfg.desktop.full_app_scan = False
    monkeypatch.setattr(config_mod.Config, "load", staticmethod(lambda: cfg))
    monkeypatch.setattr(config_mod, "check_session_budget", lambda actual: "too many sessions")

    cli._show()

    captured = capsys.readouterr()
    assert "user     = alice" in captured.out
    assert "password = ***" in captured.out
    assert "secret" not in captured.out
    assert "askpass  = (not set)" in captured.out
    assert "full_app_scan" in captured.out
    assert "WARNING: too many sessions" in captured.err


def test_cli_config_set_validates_key_value_and_auto(monkeypatch, capsys):
    import pytest

    from winpodx.cli import config_cmd as cli
    from winpodx.core import config as config_mod

    cfg = Config()
    monkeypatch.setattr(config_mod.Config, "load", staticmethod(lambda: cfg))

    for key, value, auto, expected in (
        ("pod", "1", False, "Key format"),
        ("pod.missing", "1", False, "Unknown config key"),
        ("pod.timezone", "UTC", True, "mutually exclusive"),
        ("rdp.ip", None, True, "--auto not yet supported"),
        ("rdp.ip", None, False, "Missing value"),
        ("rdp.port", "not-int", False, "Invalid integer value"),
    ):
        with pytest.raises(SystemExit) as exc:
            cli._set(key, value, auto=auto)
        assert exc.value.code == 1
        assert expected in capsys.readouterr().out


def test_cli_config_set_parses_bool_int_string_and_clamps(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.cli import config_cmd as cli
    from winpodx.core import config as config_mod

    warnings = []
    monkeypatch.setattr(
        config_mod,
        "check_session_budget",
        lambda cfg: warnings.append((cfg.pod.max_sessions, cfg.pod.ram_gb)) or "oversubscribed",
    )

    cli._set("pod.auto_start", "yes")
    assert Config.load().pod.auto_start is True
    assert "Set pod.auto_start = True" in capsys.readouterr().out

    cli._set("pod.max_sessions", "999")
    loaded = Config.load()
    assert loaded.pod.max_sessions == 50
    captured = capsys.readouterr()
    assert "Set pod.max_sessions = 50" in captured.out
    assert "WARNING: oversubscribed" in captured.err
    assert warnings[-1][0] == 50

    cli._set("rdp.user", "bob")
    assert Config.load().rdp.user == "bob"
    assert "Set rdp.user = bob" in capsys.readouterr().out


def test_cli_config_set_extra_ports_parses_list_and_recreates(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.cli import config_cmd as cli

    applied = []
    monkeypatch.setattr(
        cli, "_apply_compose_change", lambda cfg: applied.append(cfg.pod.extra_ports)
    )
    cli._set("pod.extra_ports", "0.0.0.0:27015:27015/udp,25000:30000/tcp")

    assert Config.load().pod.extra_ports == [
        "127.0.0.1:25000:30000/tcp",
        "0.0.0.0:27015:27015/udp",
    ]
    assert applied == [Config.load().pod.extra_ports]
    cli._set("pod.extra_ports", "")
    assert Config.load().pod.extra_ports == []


def test_cli_config_set_extra_ports_rejects_invalid_without_saving(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    import pytest

    from winpodx.cli import config_cmd as cli

    with pytest.raises(SystemExit) as exc:
        cli._set("pod.extra_ports", "80/tcp")

    assert exc.value.code == 1
    assert not Config.path().exists()


def test_cli_config_set_refuses_rdp_port_colliding_with_extra_forward(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    import pytest

    from winpodx.cli import config_cmd as cli

    cfg = Config()
    cfg.pod.extra_ports = ["25000:30000/tcp"]
    cfg.save()

    with pytest.raises(SystemExit) as exc:
        cli._set("rdp.port", "25000")

    assert exc.value.code == 1
    assert Config.load().rdp.port == 3390
    assert Config.load().pod.extra_ports == ["127.0.0.1:25000:30000/tcp"]


def test_cli_config_set_auto_timezone_uses_detector(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.cli import config_cmd as cli
    from winpodx.utils import locale

    monkeypatch.setattr(locale, "detect_timezone", lambda: "Asia/Seoul")

    cli._set("pod.timezone", None, auto=True)

    assert Config.load().pod.timezone == "Asia/Seoul"
    assert "Set pod.timezone = Asia/Seoul" in capsys.readouterr().out
    assert cli._resolve_auto_value("rdp", "ip") is None


def test_cli_config_compose_change_applies_running_pod(monkeypatch, capsys):
    from types import SimpleNamespace

    from winpodx.cli import config_cmd as cli
    from winpodx.core import compose, pod

    cfg = Config()
    calls = []
    monkeypatch.setattr(compose, "generate_compose", lambda actual: calls.append("compose"))
    monkeypatch.setattr(
        pod, "pod_status", lambda actual: SimpleNamespace(state=pod.PodState.RUNNING)
    )
    monkeypatch.setattr(pod, "stop_pod", lambda actual: calls.append("stop"))
    monkeypatch.setattr(pod, "start_pod", lambda actual: calls.append("start"))

    cli._apply_compose_change(cfg)

    assert calls == ["compose", "stop", "start"]
    assert "Applying to the running container" in capsys.readouterr().out


def test_cli_config_compose_change_stopped_and_failures(monkeypatch, capsys):
    from types import SimpleNamespace

    from winpodx.cli import config_cmd as cli
    from winpodx.core import compose, pod

    cfg = Config()
    monkeypatch.setattr(compose, "generate_compose", lambda actual: None)
    monkeypatch.setattr(
        pod, "pod_status", lambda actual: SimpleNamespace(state=pod.PodState.STOPPED)
    )
    cli._apply_compose_change(cfg)
    assert "applies on the next" in capsys.readouterr().out

    monkeypatch.setattr(
        compose, "generate_compose", lambda actual: (_ for _ in ()).throw(RuntimeError("bad yaml"))
    )
    cli._apply_compose_change(cfg)
    assert "could not regenerate compose (bad yaml)" in capsys.readouterr().out

    cfg.pod.backend = "manual"
    cli._apply_compose_change(cfg)
    assert capsys.readouterr().out == ""


def test_cli_config_set_compose_wipe_and_disguise_messages(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.cli import config_cmd as cli
    from winpodx.core import config as config_mod

    applied = []
    monkeypatch.setattr(cli, "_apply_compose_change", lambda cfg: applied.append(cfg.pod.ram_gb))
    cli._set("pod.ram_gb", "8")
    assert applied == [8]

    cli._set("pod.win_version", "10")
    assert "fresh install" in capsys.readouterr().out

    monkeypatch.setattr(config_mod, "disguise_changes_devices", lambda old, new: True)
    cli._set("pod.disguise_level", "max")
    output = capsys.readouterr().out
    assert "PERMANENTLY DELETES" in output
    assert applied == [8]


def test_cli_config_import_absent_and_success(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from winpodx.cli import config_cmd as cli
    from winpodx.utils import compat

    monkeypatch.setattr(compat, "import_winapps_config", lambda: None)
    cli._import_config()
    assert "No winapps.conf found" in capsys.readouterr().out

    cfg = Config()
    cfg.rdp.user = "imported"
    monkeypatch.setattr(compat, "import_winapps_config", lambda: cfg)
    cli._import_config()
    assert Config.load().rdp.user == "imported"
    assert str(Config.path()) in capsys.readouterr().out
