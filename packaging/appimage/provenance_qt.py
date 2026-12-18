# SPDX-License-Identifier: MIT
"""Fail-closed inventory of native files retained from the PySide6 family."""

from __future__ import annotations

import csv
import hashlib
import os
import re
from pathlib import Path

from provenance_pins import SOURCE_ARCHIVE_PINS, ProvenanceError

SITE_PACKAGES = Path("opt/python/lib/python3.11/site-packages")
NOTICE_DIR = Path("usr/share/doc/winpodx/third-party")
ICU_NOTICE = NOTICE_DIR / "icu-73.2/LICENSE"
ICU_NOTICE_SHA256 = "f3005e195ff74d8812cc1f182a1c446fab678d70a10e3dada497585befee5416"
INVENTORY = Path(__file__).with_name("qt-native-inventory.txt")
_QT_NOTICE = NOTICE_DIR / "pyside6/LGPL-3.0-only.txt"
_ORPHAN_PDF = "libqpdf.so"
_GPL_MODULES = frozenset(
    "CanvasPainter Charts ChartsQml DataVisualization DataVisualizationQml Graphs GraphsWidgets "
    "Graphs2DImpl Quick3DHelpersImpl Quick3DIblBaker QuickTimeline QuickTimelineBlendTrees "
    "Lottie LottieVectorImageGenerator LottieVectorImageHelpers VirtualKeyboard "
    "VirtualKeyboardQml VirtualKeyboardSettings WaylandCompositor "
    "WaylandEglCompositorHwIntegration".split()
)
_GPL_PLUGINS = frozenset({"libqtvirtualkeyboardplugin.so", "libqlottievectorimage.so"})
_MODULE = re.compile(r"(?:libQt6|Qt)(\w+)(?:\.abi3)?\.so(?:\..+)?$")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _is_qt_package(name: str) -> bool:
    return name.startswith(("pyside6", "shiboken6"))


def _blocked(path: Path) -> bool:
    module = _MODULE.fullmatch(path.name)
    return (
        (module is not None and module[1] in _GPL_MODULES)
        or path.name in _GPL_PLUGINS
        or "wayland-graphics-integration-server" in path.parts
    )


def _load_inventory(
    inventory_path: Path,
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    wheel_lock: dict[str, tuple[str, str]] = {}
    native_lock: dict[str, tuple[str, str]] = {}
    for line in inventory_path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) == 4 and parts[0] == "wheel":
            _, package, version, digest = parts
            if _is_qt_package(package) and package not in wheel_lock and _SHA256.fullmatch(digest):
                wheel_lock[package] = (version, digest)
                continue
        if len(parts) == 3:
            digest, package, path = parts
            if path not in native_lock and _SHA256.fullmatch(digest):
                native_lock[path] = (digest, package)
                continue
        raise ProvenanceError(f"invalid reviewed Qt native inventory row: {line}")
    return wheel_lock, native_lock


def _installed_file_owners(
    appdir: Path, site: Path, wheel_lock: dict[str, tuple[str, str]]
) -> dict[Path, str | None]:
    owners: dict[Path, str | None] = {}
    for package, (version, _) in wheel_lock.items():
        record = site / f"{package}-{version}.dist-info/RECORD"
        if not record.is_file():
            raise ProvenanceError(f"installed Qt wheel RECORD missing: {record}")
        with record.open(encoding="utf-8", newline="") as entries:
            for row in csv.reader(entries):
                if not row or not row[0]:
                    raise ProvenanceError(f"empty path in installed Qt wheel RECORD: {record}")
                file = Path(os.path.abspath(site / row[0]))
                if not file.is_relative_to(appdir) or not file.resolve().is_relative_to(appdir):
                    raise ProvenanceError(f"Qt wheel RECORD path outside the AppDir: {row[0]}")
                # Non-native files (such as type stubs) can have multiple owners.
                if owners.setdefault(file, package) != package:
                    owners[file] = None
    return owners


def collect_qt_native(appdir: Path, wheels: dict, inventory_path: Path = INVENTORY) -> list[dict]:
    """Match the installed wheel archives, post-prune ELF set and retained bytes."""
    wheel_lock, expected = _load_inventory(inventory_path)
    reported = {}
    for wheel in wheels["wheels"]:
        name = re.sub(r"[-_.]+", "_", wheel["name"]).lower()
        if _is_qt_package(name):
            if name in reported:
                raise ProvenanceError(f"duplicate Qt family wheel in pip report: {name}")
            reported[name] = (wheel["version"], wheel["sha256"])
    if not wheel_lock or reported != wheel_lock:
        changed = sorted(
            name
            for name in wheel_lock.keys() | reported.keys()
            if wheel_lock.get(name) != reported.get(name)
        )
        raise ProvenanceError(f"Qt family wheel version/SHA256 differs from review: {changed}")

    appdir = appdir.resolve()
    site = appdir / SITE_PACKAGES
    owners = _installed_file_owners(appdir, site, wheel_lock)
    candidates = set(owners)
    # Also catch files absent from RECORD but present in the wheel package trees.
    for root in site.iterdir():
        if _is_qt_package(root.name.lower()):
            candidates.add(root)
            candidates.update(root.rglob("*"))

    found: dict[str, tuple[str, str]] = {}
    for file in sorted(candidates):
        if not file.exists() and not file.is_symlink():
            continue  # Removed by the prune.
        path = file.relative_to(appdir)
        if _blocked(path):
            raise ProvenanceError(f"GPL-only Qt component survived the AppImage prune: {path}")
        if file.name == _ORPHAN_PDF:
            raise ProvenanceError(f"orphan Qt PDF plugin survived the AppImage prune: {path}")
        if file.is_symlink():
            raise ProvenanceError(f"unexpected link in Qt wheel payload: {path}")
        if not file.is_file():
            continue
        with file.open("rb") as binary:
            if binary.read(4) != b"\x7fELF":
                continue
            key = os.path.relpath(file, site)
            if key not in expected:
                raise ProvenanceError(f"unreviewed native Qt file: {path}")
            digest, package = expected.pop(key)
            if owners.get(file) != package:
                raise ProvenanceError(f"Qt native file wheel owner differs from review: {path}")
            hasher = hashlib.sha256(b"\x7fELF")
            while chunk := binary.read(1024 * 1024):
                hasher.update(chunk)
            sha256 = hasher.hexdigest()
            if sha256 != digest:
                raise ProvenanceError(f"Qt native file differs from the reviewed bytes: {path}")
            found[key] = (sha256, package)
    if not found:
        raise ProvenanceError("no reviewed Qt native files found")
    if expected:
        missing = ", ".join(sorted(expected))
        raise ProvenanceError(f"incomplete Qt native inventory; missing: {missing}")

    qt, bindings = (
        next(pin for pin in SOURCE_ARCHIVE_PINS if pin.name == name)
        for name in ("qt-everywhere-src", "pyside-setup-everywhere-src")
    )
    if wheels.get("qt_version") != qt.version:
        raise ProvenanceError(f"bundled Qt version does not match reviewed source: {qt.version}")
    if not (appdir / _QT_NOTICE).is_file():
        raise ProvenanceError(f"Qt LGPL notice missing: {_QT_NOTICE}")
    icu_notice = appdir / ICU_NOTICE
    if (
        not icu_notice.is_file()
        or hashlib.sha256(icu_notice.read_bytes()).hexdigest() != ICU_NOTICE_SHA256
    ):
        raise ProvenanceError(f"ICU 73.2 notice missing or altered: {ICU_NOTICE}")

    records = []
    for path, (sha256, package) in sorted(found.items()):
        if wheel_lock[package][0] != bindings.version:
            raise ProvenanceError(
                f"{path}: no matching reviewed {package} {bindings.version} wheel"
            )
        if path.startswith("PySide6/Qt/lib/libicu"):
            owner, version = "ICU", "73.2"
            license_name = "ICU 73.2 (Unicode Data Files and Software with third-party notices)"
            notice = ICU_NOTICE
            source = {"url": "https://github.com/unicode-org/icu/tree/release-73-2/icu4c"}
        else:
            owner = "Qt" if path.startswith("PySide6/Qt/") else package
            pin = qt if owner == "Qt" else bindings
            version, license_name, notice = pin.version, "LGPL-3.0-only", _QT_NOTICE
            source = {"url": pin.url, "sha256": pin.sha256}
        records.append(
            {
                "path": Path(os.path.normpath(SITE_PACKAGES / path)).as_posix(),
                "sha256": sha256,
                "owner": owner,
                "package": package,
                "version": version,
                "license": license_name,
                "notice": notice.as_posix(),
                "source": source,
            }
        )
    return records
