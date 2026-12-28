# SPDX-License-Identifier: MIT
"""CLI for the bare-metal disguise's optional patched-QEMU image (#246).

``winpodx disguise build-image`` builds a custom dockur image whose QEMU has the
ACPI OEM + disk-model strings patched to the HOST's real values (so the guest
reports your machine, not "BOCHS" / "QEMU HARDDISK"), then points
``cfg.pod.disguise_image`` at it. The build runs locally — winpodx ships only
the recipe (packaging/qemu-disguise/), never a patched binary, and the host
values are read at build time into your local image, never committed.
"""

from __future__ import annotations

import argparse
import glob
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from winpodx.core.i18n import tr
from winpodx.core.pod.remote import runtime_env

_DISGUISE_TAG = "winpodx-windows-disguise"


def handle_disguise(args: argparse.Namespace) -> None:
    """Route ``winpodx disguise`` subcommands."""
    if getattr(args, "disguise_command", None) == "build-image":
        _build_image(args)
    else:
        print(tr("Usage: winpodx disguise build-image"))
        sys.exit(1)


def _recipe_dir() -> Path | None:
    """Locate packaging/qemu-disguise (bundle install or source checkout)."""
    from winpodx.utils.paths import bundle_dir

    candidates = [bundle_dir() / "packaging" / "qemu-disguise"]
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidates.append(parent / "packaging" / "qemu-disguise")
    for c in candidates:
        if (c / "Dockerfile").is_file():
            return c
    return None


def _host_dmi(name: str) -> str:
    try:
        return (Path("/sys/class/dmi/id") / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _host_disk_model() -> str:
    """Real disk model from /sys/block (world-readable), skipping virtual/QEMU."""
    for model_path in sorted(glob.glob("/sys/block/*/device/model")):
        dev = model_path.split("/")[3]
        if dev.startswith(("loop", "zram", "dm-", "sr", "md")):
            continue
        try:
            model = Path(model_path).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if model and "QEMU" not in model.upper():
            return model
    return ""


def _qemu_version(backend: str, image: str, *, env: Mapping[str, str] | None = None) -> str:
    """Read the QEMU version inside the pinned dockur image (best-effort)."""
    try:
        out = subprocess.run(
            [backend, "run", "--rm", "--entrypoint", "qemu-system-x86_64", image, "--version"],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"version\s+(\d+\.\d+\.\d+)", out)
    return m.group(1) if m else ""


def pinned_dockur_version(cfg) -> str | None:  # type: ignore[no-untyped-def]
    """dockur version of the image a patched build would be based on.

    Read off the pin itself, NOT ``config/oem/VERSIONS.txt``: that file tracks
    what upstream currently ships and is decoupled from the pin on purpose, so
    comparing against it would call a correctly-pinned image stale as soon as
    the weekly watcher bumps a baseline. Reading the pin means staleness
    follows whatever dockur image winpodx actually uses, with no second place
    to keep in sync.
    """
    from winpodx.core.config import DOCKUR_IMAGE_PIN

    backend = cfg.pod.backend if cfg.pod.backend in ("podman", "docker") else "podman"
    return _image_label_version(backend, cfg.pod.image or DOCKUR_IMAGE_PIN, env=runtime_env(cfg))


def _image_label_version(
    backend: str, image: str, *, env: Mapping[str, str] | None = None
) -> str | None:
    """``org.opencontainers.image.version`` of a local image, if readable."""
    try:
        proc = subprocess.run(
            [
                backend,
                "image",
                "inspect",
                image,
                "--format",
                '{{index .Config.Labels "org.opencontainers.image.version"}}',
            ],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    return value.lstrip("v") or None


def disguise_image_is_stale(cfg) -> bool | None:  # type: ignore[no-untyped-def]
    """Is the local patched image built on an older dockur than the pin?

    Returns ``True`` (stale -- switching to it would make dockur reinstall the
    guest), ``False`` (current), or ``None`` when there is nothing to compare:
    no image built, or either version unreadable. ``None`` must stay silent --
    a false alarm here would push people into a needless 20-40 minute rebuild.
    """
    tag = (getattr(cfg.pod, "disguise_image", "") or "").strip()
    if not tag:
        if not disguise_image_present(cfg):
            return None
        tag = _DISGUISE_TAG
    backend = cfg.pod.backend if cfg.pod.backend in ("podman", "docker") else "podman"
    built_on = _image_label_version(backend, tag, env=runtime_env(cfg))
    expected = pinned_dockur_version(cfg)
    if not built_on or not expected:
        return None
    return built_on != expected


def disguise_image_present(cfg) -> bool:  # type: ignore[no-untyped-def]
    """True if the patched-QEMU disguise image already exists locally.

    Lets callers (e.g. the GUI switching to hardened mode) decide whether a
    build is needed without rebuilding the ~20-40 min image every time.
    """
    backend = cfg.pod.backend if cfg.pod.backend in ("podman", "docker") else "podman"
    try:
        return (
            subprocess.run(
                [backend, "image", "inspect", _DISGUISE_TAG],
                capture_output=True,
                text=True,
                timeout=30,
                env=runtime_env(cfg),
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def build_disguise_image(cfg, *, on_line=None, should_cancel=None) -> bool:  # type: ignore[no-untyped-def]
    """Build the patched-QEMU disguise image locally. Returns True on success.

    Compiles QEMU with the ACPI OEM + disk-model strings patched to the HOST's
    real values (~20-40 min). Streams build output line-by-line to ``on_line``
    (a callable taking one str) and aborts if ``should_cancel`` returns True.
    On success sets ``cfg.pod.disguise_image`` + saves. Never raises -- returns
    False on any failure so callers can fall back.

    LOCAL-ONLY: winpodx ships the recipe (packaging/qemu-disguise/), never a
    patched binary, and the host values are read into the local image, never
    committed -- so there is no GPL-binary redistribution and no host identity
    in git.
    """
    from winpodx.core.config import DOCKUR_IMAGE_PIN

    def _emit(line: str) -> None:
        if on_line is not None:
            try:
                on_line(line)
            except Exception:  # noqa: BLE001
                pass

    recipe = _recipe_dir()
    if recipe is None:
        _emit("disguise build: recipe not found (packaging/qemu-disguise); need a source checkout")
        return False

    backend = cfg.pod.backend if cfg.pod.backend in ("podman", "docker") else "podman"
    pin = cfg.pod.image or DOCKUR_IMAGE_PIN
    qver = _qemu_version(backend, pin, env=runtime_env(cfg)) or "10.0.8"
    vendor = _host_dmi("sys_vendor") or _host_dmi("bios_vendor")
    disk = _host_disk_model()

    build_args = ["--build-arg", f"DOCKUR_IMAGE={pin}", "--build-arg", f"QEMU_VERSION={qver}"]
    if vendor:
        build_args += ["--build-arg", f"ACPI_OEM6={vendor}", "--build-arg", f"ACPI_OEM8={vendor}"]
    if disk:
        build_args += ["--build-arg", f"DISK_MODEL={disk}"]

    cmd = [
        backend,
        "build",
        "-t",
        _DISGUISE_TAG,
        *build_args,
        "-f",
        str(recipe / "Dockerfile"),
        str(recipe),
    ]
    _emit(
        f"Building {_DISGUISE_TAG} from {pin} (QEMU {qver}); "
        f"ACPI/disk = {vendor or '(default)'} / {disk or '(default)'}; compiling, ~20-40 min..."
    )
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=runtime_env(cfg),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _emit(f"disguise build: failed to start ({exc})")
        return False

    if proc.stdout is not None:
        for line in proc.stdout:
            _emit(line.rstrip())
            if should_cancel is not None and should_cancel():
                proc.terminate()
                _emit("disguise build: cancelled")
                return False
    rc = proc.wait()
    if rc != 0:
        _emit(f"disguise build: FAILED (exit {rc})")
        return False

    cfg.pod.disguise_image = _DISGUISE_TAG
    cfg.save()
    _emit(f"disguise build: done -> {_DISGUISE_TAG}")
    return True


def _build_image(args: argparse.Namespace) -> None:
    from winpodx.core.config import Config

    cfg = Config.load()
    if not build_disguise_image(cfg, on_line=print):
        print(tr("Build failed. See the output above."))
        sys.exit(1)
    print(
        tr(
            "Built {tag} and set pod.disguise_image. To use it:\n"
            "  winpodx config set pod.disguise_level max\n"
            "  winpodx pod recreate --wipe-storage"
        ).format(tag=_DISGUISE_TAG)
    )
