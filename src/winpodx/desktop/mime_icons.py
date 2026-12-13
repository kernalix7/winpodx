# SPDX-License-Identifier: MIT
"""Publish opt-in Windows document icons in the user's shared MIME database."""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from winpodx.desktop._svg_export import _validated_png_dimensions
from winpodx.desktop.entry import _HICOLOR_SIZES
from winpodx.desktop.icons import _ensure_index_theme
from winpodx.utils.paths import data_dir

log = logging.getLogger(__name__)

_NS = "http://www.freedesktop.org/standards/shared-mime-info"
_XML_DECL = b'<?xml version="1.0" encoding="UTF-8"?>\n'
_LEGACY_HEADER = _XML_DECL + b"<!-- winpodx:document-icons:v1 -->\n"
_XML_HEADER = _XML_DECL + b"<!-- winpodx:document-icons:v2 -->\n"
_PREFIX = "winpodx-document-"
_SLUG = r"[a-z0-9_-]{1,64}"
_PACKAGE = re.compile(rf"{_PREFIX}({_SLUG})\.xml")
_MIME = re.compile(r"[a-z0-9][a-z0-9.+_-]{0,126}/[a-z0-9][a-z0-9.+_-]{0,126}")
_SIZED_DIRS = tuple(f"{size}x{size}" for size in _HICOLOR_SIZES)
_ASSET_RECORD = re.compile(rb"<!-- ([0-9]{1,3}x[0-9]{1,3}) ([a-f0-9]{64}) -->\n")
_PENDING_REBUILD = ".winpodx-document-rebuild-pending"
_LOCK_FILE = ".winpodx-document.lock"
_MAX_PNG_BYTES = 16 * 1024


@dataclass(frozen=True)
class _Asset:
    size: str
    digest: str


def _icon_name(slug: str, mime: str, asset: _Asset | None = None) -> str:
    digest = hashlib.sha256(mime.encode("ascii")).hexdigest()[:16]
    name = f"{_PREFIX}{slug}-{digest}"
    return f"{name}-{asset.digest[:16]}" if asset is not None else name


def _root() -> Path:
    root = data_dir().parent
    return root if root.is_absolute() else Path.home() / ".local" / "share"


def _safe_dir(root: Path, *parts: str, create: bool = False) -> Path | None:
    """Check every directory below the XDG boundary before descending into it."""
    try:
        if create:
            root.mkdir(parents=True, exist_ok=True)
        path = root
        for part in (None, *parts):
            if part is not None:
                path /= part
                if create:
                    path.mkdir(exist_ok=True)
            if not stat.S_ISDIR(path.lstat().st_mode):
                log.warning("Refusing to use a non-directory for document icons: %s", path)
                return None
        return path
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("Could not access document icon directory %s: %s", root, exc)
        return None


def _read_package(path: Path) -> tuple[bytes, ET.Element | None]:
    try:
        # A link may be a legitimate external override but is never ours.
        if not stat.S_ISREG(path.stat().st_mode):
            return b"", None
        contents = path.read_bytes()
        owned_header = contents.startswith((_XML_HEADER, _LEGACY_HEADER))
        marked = contents if owned_header and not path.is_symlink() else b""
        return marked, ET.fromstring(contents)
    except (OSError, ET.ParseError) as exc:
        log.debug("Could not read MIME package %s: %s", path, exc)
        return b"", None


def _packages(
    path: Path,
) -> tuple[dict[str, dict[str, _Asset]], set[str], set[str], set[str]]:
    """Return asset manifests per app, blocked slugs, known types and overrides."""
    owned: dict[str, dict[str, _Asset]] = {}
    blocked: set[str] = set()
    known: set[str] = set()
    overrides: set[str] = set()
    for package in sorted(path.iterdir()):
        if package.suffix != ".xml":
            continue
        slug_match = _PACKAGE.fullmatch(package.name)
        slug = slug_match[1] if slug_match else None
        marked, tree = _read_package(package)
        nodes = tree.findall(f"{{{_NS}}}mime-type") if tree is not None else ()
        if slug is not None:
            if marked:
                mimes = [mime for node in nodes if _MIME.fullmatch(mime := node.get("type", ""))]
                if marked.startswith(_LEGACY_HEADER):
                    # The old package proves XML ownership, never PNG ownership.
                    if marked == _package_bytes(slug, dict.fromkeys(mimes), legacy=True):
                        owned[slug] = {}
                        continue
                else:
                    records = _ASSET_RECORD.findall(marked)
                    if len(records) == len(mimes):
                        assets = {
                            mime: _Asset(size.decode("ascii"), digest.decode("ascii"))
                            for mime, (size, digest) in zip(mimes, records, strict=True)
                        }
                        if all(asset.size in _SIZED_DIRS for asset in assets.values()) and (
                            marked == _package_bytes(slug, assets)
                        ):
                            owned[slug] = assets
                            continue
            blocked.add(slug)
        for node in nodes:
            mime = node.get("type", "")
            if not _MIME.fullmatch(mime):
                continue
            known.add(mime)
            if (
                node.find(f"{{{_NS}}}icon") is not None
                or node.find(f"{{{_NS}}}generic-icon") is not None
            ):
                overrides.add(mime)
    return owned, blocked, known, overrides


def _system_types() -> set[str]:
    known: set[str] = set()
    data_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    for base in map(Path, data_dirs.split(os.pathsep)):
        if not base.is_absolute():
            continue
        try:
            types = base / "mime" / "types"
            if types.is_file():
                known.update(types.read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeError):
            continue
    return known


def _cached_overrides(mime_root: Path) -> set[str]:
    overrides: set[str] = set()
    try:
        index = mime_root / "icons"
        if not index.is_file():
            return overrides
        rows = index.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return overrides
    for row in rows:
        mime, _, name = row.partition(":")
        if not name or not _MIME.fullmatch(mime):
            continue
        # An earlier WinPodX package can still be in the compiled cache, e.g.
        # after removing it without update-mime-database installed.
        digest = hashlib.sha256(mime.encode("ascii")).hexdigest()[:16]
        if not re.fullmatch(rf"{_PREFIX}{_SLUG}-{digest}(?:-[0-9a-f]{{16}})?", name):
            overrides.add(mime)
    return overrides


def _user_icon_paths(root: Path) -> dict[str, set[Path]]:
    icons: dict[str, set[Path]] = {}
    # A manually installed icon named after the MIME itself is an override,
    # even if there is no companion MIME package (including legacy ~/.icons).
    for base in (root / "icons", root / "pixmaps", Path.home() / ".icons"):
        for directory, _, files in os.walk(base):
            parent = Path(directory)
            if parent != base and "mimetypes" not in parent.relative_to(base).parts:
                continue
            for filename in files:
                path = parent / filename
                if path.suffix in {".png", ".svg", ".xpm", ".svgz"}:
                    icons.setdefault(path.stem, set()).add(path)
    return icons


def _png_bucket(data: bytes) -> str | None:
    # Reuse the bounded chunk validator; this does not decode or resize pixels.
    if not isinstance(data, bytes) or len(data) > _MAX_PNG_BYTES:
        return None
    dimensions = _validated_png_dimensions(data)
    if dimensions is None:
        return None
    largest = max(dimensions)
    size = min(_HICOLOR_SIZES, key=lambda size: (abs(size - largest), size))
    return f"{size}x{size}"


def _save(path: Path, data: bytes, *, owned: bool) -> tuple[bool, bool]:
    """Return (usable, changed), writing atomically and never following links."""
    tmp: Path | None = None
    try:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None:
            if not owned or not stat.S_ISREG(mode):
                return False, False
            if path.read_bytes() == data:
                return True, False
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{_PREFIX}", delete=False) as fh:
            tmp = Path(fh.name)
            fh.write(data)
        if mode is None:
            # Link rather than replace to avoid clobbering a newly created file.
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
            tmp = None
        return True, True
    except OSError as exc:
        log.warning("Could not publish document icon file %s: %s", path, exc)
        return False, False
    finally:
        if tmp is not None:
            _unlink(tmp)


def _unlink(path: Path) -> bool:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("Could not remove document icon file %s: %s", path, exc)
        return False


def _package_bytes(
    slug: str, entries: Mapping[str, _Asset | None], *, legacy: bool = False
) -> bytes:
    # MIME names, size buckets and digests are validated ASCII tokens.
    body = [f'<mime-info xmlns="{_NS}">\n']
    for mime, asset in sorted(entries.items()):
        name = _icon_name(slug, mime, asset)
        record = f"<!-- {asset.size} {asset.digest} -->" if asset else ""
        body.append(f'  <mime-type type="{mime}"><icon name="{name}"/></mime-type>{record}\n')
    body.append("</mime-info>\n")
    return (_LEGACY_HEADER if legacy else _XML_HEADER) + "".join(body).encode("ascii")


def _asset_path(
    root: Path, slug: str, mime: str, asset: _Asset, *, create: bool = False
) -> Path | None:
    directory = _safe_dir(root, "icons", "hicolor", asset.size, "mimetypes", create=create)
    return directory / f"{_icon_name(slug, mime, asset)}.png" if directory is not None else None


def _matches_png(path: Path, asset: _Asset) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_PNG_BYTES:
                return False
            content = stream.read(_MAX_PNG_BYTES + 1)
        return hashlib.sha256(content).hexdigest() == asset.digest
    except OSError:
        return False


def _remove_pngs(
    root: Path, slug: str, old: Mapping[str, _Asset], keep: Mapping[str, _Asset]
) -> None:
    for mime, asset in old.items():
        if keep.get(mime) != asset:
            path = _asset_path(root, slug, mime, asset)
            if path is not None and _matches_png(path, asset):
                _unlink(path)


@contextmanager
def _mime_lock(mime_root: Path) -> Iterator[bool]:
    """Hold the same lock as uninstall through manifest and database changes."""
    fd = None
    try:
        try:
            fd = os.open(
                mime_root / _LOCK_FILE,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
            )
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("lock is not a regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            log.warning("Could not lock the user MIME database: %s", exc)
            yield False
        else:
            yield True
    finally:
        # Keep the lock file in place so callers always lock the same inode.
        if fd is not None:
            os.close(fd)


def _mark_pending(mime_root: Path) -> bool:
    marker = mime_root / _PENDING_REBUILD
    try:
        try:
            with marker.open("xb"):
                pass
        except FileExistsError:
            return stat.S_ISREG(marker.lstat().st_mode)
        return True
    except OSError as exc:
        log.warning("Could not record pending user MIME database update: %s", exc)
        return False


def _rebuild(mime_root: Path) -> None:
    marker = mime_root / _PENDING_REBUILD
    try:
        if not stat.S_ISREG(marker.lstat().st_mode):
            return
        # The external updater also writes generated files and top-level media
        # directories. Do not let it follow a link out of the user's MIME root.
        for path in mime_root.iterdir():
            if path.is_symlink() or (
                path.name != "packages"
                and path.is_dir()
                and any(child.is_symlink() for child in path.iterdir())
            ):
                log.warning("Refusing to update the MIME database through a symlink: %s", path)
                return
        subprocess.run(
            ["update-mime-database", str(mime_root)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        _unlink(marker)
    except FileNotFoundError as exc:
        if exc.filename != str(marker):
            log.warning("Could not update the user MIME database: %s", exc)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Could not update the user MIME database: %s", exc)


def sync_mime_icons(apps: Mapping[str, Mapping[str, bytes]]) -> None:
    """Reconcile all WinPodX document icons; the lexicographically first app wins."""
    if apps and shutil.which("update-mime-database") is None:
        log.warning("Cannot import Windows document icons: update-mime-database is unavailable")
        return
    root = _root()
    packages = _safe_dir(root, "mime", "packages", create=bool(apps))
    if packages is None:
        return
    with _mime_lock(packages.parent) as acquired:
        if acquired:
            _sync_mime_icons_locked(root, packages, apps)


def _sync_mime_icons_locked(
    root: Path, packages: Path, apps: Mapping[str, Mapping[str, bytes]]
) -> None:
    try:
        owned, blocked, known, overrides = _packages(packages)
    except OSError as exc:
        log.warning("Could not inspect user MIME packages: %s", exc)
        return
    if apps:
        known.update(_system_types())
        overrides.update(_cached_overrides(packages.parent))
        user_icons = _user_icon_paths(root)
    else:
        user_icons = {}

    claimed: set[str] = set()
    has_icons = False
    mime_root = packages.parent
    for slug in sorted(set(apps) | owned.keys()):
        if not re.fullmatch(_SLUG, slug) or slug in blocked:
            continue
        previous = owned.get(slug, {})
        selected: dict[str, _Asset] = {}
        created: dict[str, _Asset] = {}
        for mime, data in sorted(apps.get(slug, {}).items()):
            if mime not in known or mime in overrides or mime in claimed:
                continue
            if not _MIME.fullmatch(mime) or mime.startswith("x-scheme-handler/"):
                continue
            if mime.replace("/", "-") in user_icons:
                continue
            size = _png_bucket(data)
            if size is None:
                continue
            asset = _Asset(size, hashlib.sha256(data).hexdigest())
            name = _icon_name(slug, mime, asset)
            path = _asset_path(root, slug, mime, asset, create=True)
            if path is None:
                continue
            existing_icons = user_icons.get(name)
            already_owned = previous.get(mime) == asset and _matches_png(path, asset)
            if existing_icons and (not already_owned or existing_icons != {path}):
                continue
            # Content-addressed assets are immutable; never replace a PNG.
            usable, written = (True, False) if already_owned else _save(path, data, owned=False)
            if usable:
                selected[mime] = asset
                if written:
                    created[mime] = asset
        package = packages / f"{_PREFIX}{slug}.xml"
        if selected:
            if selected != previous and not (
                _mark_pending(mime_root)
                and _save(package, _package_bytes(slug, selected), owned=slug in owned)[0]
            ):
                _remove_pngs(root, slug, created, {})
                continue
            claimed.update(selected)
            has_icons = True
        elif slug in owned:
            if not (_mark_pending(mime_root) and _unlink(package)):
                continue
        _remove_pngs(root, slug, previous, selected)
    if has_icons:
        theme = _safe_dir(root, "icons", "hicolor")
        if theme is not None:
            _ensure_index_theme(theme)
    _rebuild(mime_root)


def remove_mime_icons(app_name: str | None = None) -> None:
    """Remove one app's or all WinPodX-owned user MIME icon files."""
    if app_name is not None and not re.fullmatch(_SLUG, app_name):
        return
    root = _root()
    packages = _safe_dir(root, "mime", "packages")
    if packages is None:
        return
    with _mime_lock(packages.parent) as acquired:
        if acquired:
            _remove_mime_icons_locked(root, packages, app_name)


def _remove_mime_icons_locked(root: Path, packages: Path, app_name: str | None) -> None:
    try:
        if next(packages.glob(f"{_PREFIX}*.xml"), None) is None:
            _rebuild(packages.parent)
            return
        owned, _, _, _ = _packages(packages)
    except OSError as exc:
        log.warning("Could not inspect user MIME packages: %s", exc)
        return
    mime_root = packages.parent
    for slug, assets in owned.items():
        if app_name is not None and slug != app_name:
            continue
        if _mark_pending(mime_root) and _unlink(packages / f"{_PREFIX}{slug}.xml"):
            _remove_pngs(root, slug, assets, {})
    _rebuild(mime_root)
