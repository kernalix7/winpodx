# SPDX-License-Identifier: MIT
"""Fail-closed inventory of native files retained from the PySide6 family."""

from __future__ import annotations

import hashlib
import re
from itertools import chain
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


def _blocked(path: Path) -> bool:
    module = _MODULE.fullmatch(path.name)
    return (
        (module is not None and module[1] in _GPL_MODULES)
        or path.name in _GPL_PLUGINS
        or "wayland-graphics-integration-server" in path.parts
    )


def collect_qt_native(appdir: Path, wheels: dict, inventory_path: Path = INVENTORY) -> list[dict]:
    """Match the post-prune ELF set and bytes to reviewed x86-64 wheel files."""
    expected: dict[str, tuple[str, str]] = {}
    for line in inventory_path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        digest, package, path = line.split()
        if path in expected or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ProvenanceError(f"invalid reviewed Qt native inventory row: {line}")
        expected[path] = (digest, package)

    site = appdir / SITE_PACKAGES
    found: dict[str, tuple[str, str]] = {}
    for root in sorted(site.iterdir()):
        if not root.name.lower().startswith(("pyside6", "shiboken6")):
            continue
        for file in chain((root,), root.rglob("*")):
            path = file.relative_to(site)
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
                key = path.as_posix()
                if key not in expected:
                    raise ProvenanceError(f"unreviewed native Qt file: {path}")
                digest, package = expected.pop(key)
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
    wheel_versions = {
        re.sub(r"[-_.]+", "_", wheel["name"]).lower(): wheel["version"]
        for wheel in wheels["wheels"]
    }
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
        if wheel_versions.get(package) != bindings.version:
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
                "path": (SITE_PACKAGES / path).as_posix(),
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
