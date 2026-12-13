# SPDX-License-Identifier: MIT
"""User-scope shared MIME icon publishing and cleanup."""

from __future__ import annotations

import hashlib
import os
import select
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

import pytest

from winpodx.desktop import mime_icons

_NS = "http://www.freedesktop.org/standards/shared-mime-info"
_DOC = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_SHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TEXT = "text/plain"


def _png(size: int, value: int = 32) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        content = kind + data
        return struct.pack(">I", len(data)) + content + struct.pack(">I", zlib.crc32(content))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + bytes([value, 0, 0, 255]) * size) * size))
        + chunk(b"IEND", b"")
    )


def _package(data: Path, slug: str) -> Path:
    return data / "mime" / "packages" / f"winpodx-document-{slug}.xml"


def _icon(data: Path, slug: str, mime: str, size: int, payload: bytes | None = None) -> Path:
    digest = hashlib.sha256(mime.encode("ascii")).hexdigest()[:16]
    checksum = hashlib.sha256(_png(size) if payload is None else payload).hexdigest()[:16]
    return (
        data
        / "icons"
        / "hicolor"
        / f"{size}x{size}"
        / "mimetypes"
        / f"winpodx-document-{slug}-{digest}-{checksum}.png"
    )


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture
def xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[list[str]]]:
    data = tmp_path / "data"
    system = tmp_path / "system"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("XDG_DATA_DIRS", str(system))
    _write(system / "mime" / "types", f"{_DOC}\n{_SHEET}\n{_TEXT}\n".encode())
    calls: list[list[str]] = []

    def update(argv: list[str], *, check: bool, capture_output: bool, timeout: int) -> None:
        assert check and capture_output and timeout == 30
        calls.append(argv)

    monkeypatch.setattr(mime_icons.shutil, "which", lambda name: name)
    monkeypatch.setattr(mime_icons.subprocess, "run", update)
    return data, calls


def test_publish_reconcile_and_remove(xdg: tuple[Path, list[list[str]]]) -> None:
    data, calls = xdg
    payload = _png(32)
    apps = {"word": {_DOC: payload}, "excel": {_SHEET: payload}}
    mime_icons.sync_mime_icons(apps)

    update = ["update-mime-database", str(data / "mime")]
    assert calls == [update]
    word_package = _package(data, "word")
    excel_package = _package(data, "excel")
    word_icon = _icon(data, "word", _DOC, 32)
    excel_icon = _icon(data, "excel", _SHEET, 32)
    assert word_icon.read_bytes() == excel_icon.read_bytes() == payload
    info = ET.parse(word_package).getroot()
    assert info.tag == f"{{{_NS}}}mime-info"
    (doc,) = info
    assert doc.tag == f"{{{_NS}}}mime-type"
    assert doc.attrib == {"type": _DOC}
    (element,) = doc
    assert element.tag == f"{{{_NS}}}icon"
    assert element.attrib == {"name": word_icon.stem}
    assert len(element) == 0

    mime_icons.sync_mime_icons(apps)
    assert calls == [update]

    # New content gets a new immutable asset and a new MIME icon name.
    updated_payload = _png(45, 162)
    mime_icons.sync_mime_icons({**apps, "word": {_DOC: updated_payload}})
    updated_icon = _icon(data, "word", _DOC, 48, updated_payload)
    assert updated_icon.read_bytes() == updated_payload
    assert not word_icon.exists()
    assert calls == [update, update]

    mime_icons.remove_mime_icons("word")
    assert not word_package.exists() and not updated_icon.exists()
    assert excel_package.is_file() and excel_icon.is_file()
    assert calls == [update, update, update]

    mime_icons.remove_mime_icons()
    mime_icons.remove_mime_icons()
    assert not excel_package.exists() and not excel_icon.exists()
    assert calls == [update, update, update, update]


def test_reconciliation_selects_one_app_per_mime(xdg: tuple[Path, list[list[str]]]) -> None:
    data, calls = xdg
    word = _png(32)
    other = _png(48, 48)
    mime_icons.sync_mime_icons({"z-word": {_DOC: word}})
    mime_icons.sync_mime_icons({"z-word": {_DOC: word}, "a-word": {_DOC: other, _TEXT: other}})
    assert not _package(data, "z-word").exists()
    assert not _icon(data, "z-word", _DOC, 32).exists()
    assert _icon(data, "a-word", _DOC, 48, other).read_bytes() == other
    assert _icon(data, "a-word", _TEXT, 48, other).read_bytes() == other
    assert len(calls) == 2

    mime_icons.sync_mime_icons({"z-word": {_DOC: word}})
    assert _icon(data, "z-word", _DOC, 32).read_bytes() == word
    assert not _package(data, "a-word").exists()
    assert not _icon(data, "a-word", _TEXT, 48, other).exists()

    mime_icons.sync_mime_icons({})
    assert not _package(data, "z-word").exists()
    assert not _icon(data, "z-word", _DOC, 32).exists()
    assert len(calls) == 4


def test_rejects_bad_inputs_and_unknown_types(xdg: tuple[Path, list[list[str]]]) -> None:
    data, calls = xdg
    good = _png(32)
    mime_icons.sync_mime_icons(
        {
            "../invalid": {_DOC: good},
            "a" * 65: {_DOC: good},
            "bad": {
                "invalid/../../paths": good,
                "application/not-in-installed-database": good,
                _DOC: good[:33],
                _SHEET: b"not a PNG",
                _TEXT: _png(1025),
            },
        }
    )
    assert not list(data.rglob("*.xml"))
    assert not list(data.rglob("*.png"))
    assert calls == []


def test_external_packages_and_icons_take_precedence(xdg: tuple[Path, list[list[str]]]) -> None:
    data, calls = xdg
    payload = _png(32)
    mime_icons.sync_mime_icons({"word": {_DOC: payload}})
    user_override = data / "mime" / "packages" / "Override.xml"
    override_xml = (
        f'<mime-info xmlns="{_NS}">'
        f'<mime-type type="{_DOC}"><icon name="my-word"/></mime-type>'
        "</mime-info>"
    ).encode()
    _write(user_override, override_xml)
    other_package = _package(data, "excel")
    other_xml = f'<mime-info xmlns="{_NS}"/>'.encode()
    _write(other_package, other_xml)
    external_icon = _icon(data, "sheet", _SHEET, 32)
    _write(external_icon, b"non-WinPodX icon at an otherwise matching path")
    theme_override = data / "icons" / "UserTheme" / "scalable" / "mimetypes" / "text-plain.svg"
    _write(theme_override, b"manual SVG icon")

    mime_icons.sync_mime_icons(
        {
            "word": {_DOC: payload, _TEXT: payload},
            "excel": {_SHEET: payload},
            "sheet": {_SHEET: payload},
        }
    )
    mime_icons.remove_mime_icons()
    assert not _package(data, "word").exists()
    assert not _icon(data, "word", _DOC, 32).exists()
    assert not _icon(data, "word", _TEXT, 32).exists()
    assert not _package(data, "sheet").exists()
    assert user_override.read_bytes() == override_xml
    assert other_package.read_bytes() == other_xml
    assert external_icon.read_bytes() == b"non-WinPodX icon at an otherwise matching path"
    assert theme_override.read_bytes() == b"manual SVG icon"
    assert len(calls) == 2


def test_editing_a_marked_package_makes_it_external(xdg: tuple[Path, list[list[str]]]) -> None:
    data, calls = xdg
    payload = _png(32)
    mime_icons.sync_mime_icons({"word": {_DOC: payload}})
    package = _package(data, "word")
    previous_icon = _icon(data, "word", _DOC, 32)
    edited = package.read_bytes().replace(previous_icon.stem.encode(), b"my-word-icon")
    package.write_bytes(edited)

    mime_icons.sync_mime_icons({"writer": {_DOC: payload}, "word": {_DOC: payload}})
    mime_icons.remove_mime_icons()
    assert package.read_bytes() == edited
    assert previous_icon.read_bytes() == payload
    assert not _package(data, "writer").exists()
    assert len(calls) == 1


def test_replaced_icon_and_same_name_variant_are_not_owned(
    xdg: tuple[Path, list[list[str]]],
) -> None:
    data, _ = xdg
    payload = _png(32)
    owned = _icon(data, "word", _DOC, 32)
    mime_icons.sync_mime_icons({"word": {_DOC: payload}})
    other_size = _icon(data, "word", _DOC, 48, payload)
    _write(other_size, payload)
    owned.write_bytes(b"user replaced this file")

    mime_icons.sync_mime_icons({"word": {_DOC: payload}})
    assert not _package(data, "word").exists()
    fresh = _png(32, 81)
    mime_icons.sync_mime_icons({"word": {_DOC: fresh}})
    new_icon = _icon(data, "word", _DOC, 32, fresh)
    assert new_icon.read_bytes() == fresh

    mime_icons.remove_mime_icons("word")
    assert not new_icon.exists()
    assert owned.read_bytes() == b"user replaced this file"
    assert other_size.read_bytes() == payload


def test_legacy_package_does_not_prove_png_ownership(
    xdg: tuple[Path, list[list[str]]],
) -> None:
    data, calls = xdg
    digest = hashlib.sha256(_DOC.encode("ascii")).hexdigest()[:16]
    name = f"winpodx-document-word-{digest}"
    package = _package(data, "word")
    _write(
        package,
        (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<!-- winpodx:document-icons:v1 -->\n"
            f'<mime-info xmlns="{_NS}">\n'
            f'  <mime-type type="{_DOC}"><icon name="{name}"/></mime-type>\n'
            "</mime-info>\n"
        ).encode(),
    )
    unproved = _icon(data, "word", _DOC, 32).with_name(f"{name}.png")
    _write(unproved, _png(32))
    mime_icons.remove_mime_icons("word")
    assert not package.exists()
    assert unproved.is_file()
    assert len(calls) == 1


def test_known_local_types_and_explicit_cached_override(xdg: tuple[Path, list[list[str]]]) -> None:
    data, calls = xdg
    local = "application/x-custom-local-only"
    cache = data / "mime" / "icons"
    _write(cache, f"{_DOC}:my-word-icon\n".encode())
    foreign = data / "mime" / "packages" / "custom.xml"
    definition = (
        f'<mime-info xmlns="{_NS}">'
        f'<mime-type type="{local}"><glob pattern="*.custom"/></mime-type>'
        "</mime-info>"
    ).encode()
    _write(foreign, definition)
    payload = _png(32)

    mime_icons.sync_mime_icons({"word": {_DOC: payload, local: payload}})
    assert _icon(data, "word", local, 32).read_bytes() == payload
    assert not _icon(data, "word", _DOC, 32).exists()
    assert foreign.read_bytes() == definition
    assert cache.read_bytes() == f"{_DOC}:my-word-icon\n".encode()
    assert len(calls) == 1


@pytest.mark.parametrize("relative", ["mime", "mime/packages", "icons/hicolor/32x32/mimetypes"])
def test_symlink_directories_do_not_escape_xdg(
    xdg: tuple[Path, list[list[str]]], tmp_path: Path, relative: str
) -> None:
    data, calls = xdg
    outside = tmp_path / "outside"
    outside.mkdir()
    link = data / relative
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)

    mime_icons.sync_mime_icons({"word": {_DOC: _png(32)}})
    mime_icons.remove_mime_icons()
    assert not list(outside.iterdir())
    assert link.is_symlink()
    assert calls == []


def test_updater_does_not_follow_generated_mime_dir_symlink(
    xdg: tuple[Path, list[list[str]]], tmp_path: Path
) -> None:
    data, calls = xdg
    outside = tmp_path / "outside"
    outside.mkdir()
    mime = data / "mime"
    mime.mkdir(parents=True)
    (mime / "application").symlink_to(outside, target_is_directory=True)

    mime_icons.sync_mime_icons({"word": {_DOC: _png(32)}})
    assert _package(data, "word").is_file()
    assert not list(outside.iterdir())
    assert calls == []


def test_updater_and_partial_write_failure(
    xdg: tuple[Path, list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data, _ = xdg
    link = os.link

    def reject_one_icon(source: Path, target: Path) -> None:
        if target == _icon(data, "excel", _SHEET, 32):
            raise PermissionError("test write permissions")
        link(source, target)

    def failing(argv: list[str], **_kwargs: object) -> None:
        raise mime_icons.subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(mime_icons.os, "link", reject_one_icon)
    monkeypatch.setattr(mime_icons.subprocess, "run", failing)
    payload = _png(32)
    mime_icons.sync_mime_icons({"excel": {_SHEET: payload}, "word": {_DOC: payload}})
    assert _icon(data, "word", _DOC, 32).read_bytes() == payload
    assert _package(data, "word").is_file()
    assert not _package(data, "excel").exists()
    assert not _icon(data, "excel", _SHEET, 32).exists()
    assert "test write permissions" in caplog.text
    assert "Could not update the user MIME database" in caplog.text
    mime_icons.remove_mime_icons()
    assert not _package(data, "word").exists()
    assert not _icon(data, "word", _DOC, 32).exists()


def test_pending_rebuild_survives_failed_publish_and_removal(
    xdg: tuple[Path, list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    data, calls = xdg
    marker = data / "mime" / ".winpodx-document-rebuild-pending"
    success = mime_icons.subprocess.run

    def failing(argv: list[str], **_kwargs: object) -> None:
        assert marker.is_file()
        raise mime_icons.subprocess.CalledProcessError(1, argv)

    apps = {"word": {_DOC: _png(32)}}
    monkeypatch.setattr(mime_icons.subprocess, "run", failing)
    mime_icons.sync_mime_icons(apps)
    assert marker.is_file()
    monkeypatch.setattr(mime_icons.subprocess, "run", success)
    mime_icons.sync_mime_icons(apps)
    assert not marker.exists()
    assert len(calls) == 1

    monkeypatch.setattr(mime_icons.subprocess, "run", failing)
    mime_icons.remove_mime_icons()
    assert not _package(data, "word").exists()
    assert marker.exists()
    monkeypatch.setattr(mime_icons.subprocess, "run", success)
    mime_icons.remove_mime_icons()
    assert not marker.exists()
    assert len(calls) == 2


@pytest.mark.parametrize("contender", ["refresh", "remove"])
def test_pending_rebuild_cannot_be_consumed_before_manifest_write(
    xdg: tuple[Path, list[list[str]]], monkeypatch: pytest.MonkeyPatch, contender: str
) -> None:
    data, calls = xdg
    payload = _png(32)
    package = _package(data, "word")
    marker = data / "mime" / ".winpodx-document-rebuild-pending"
    mark_pending = mime_icons._mark_pending
    update = mime_icons.subprocess.run
    children: list[subprocess.Popen[str]] = []
    worker = """
import fcntl
import sys
from winpodx.desktop import mime_icons

kernel_flock = fcntl.flock
def report_contention(fd, operation):
    try:
        kernel_flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        print("blocked", flush=True)
        kernel_flock(fd, operation)
    else:
        print("unlocked", flush=True)

fcntl.flock = report_contention
mime_icons.shutil.which = lambda name: name
mime_icons.subprocess.run = lambda *args, **kwargs: print("unexpected rebuild", flush=True)
if sys.argv[1] == "refresh":
    mime_icons.sync_mime_icons({"word": {sys.argv[2]: bytes.fromhex(sys.argv[3])}})
else:
    mime_icons.remove_mime_icons("other")
"""

    def interleave(mime_root: Path) -> bool:
        assert mark_pending(mime_root)
        assert marker.is_file() and not package.exists()
        child = subprocess.Popen(
            [sys.executable, "-c", worker, contender, _DOC, payload.hex()],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        children.append(child)
        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 10)[0], "contender never attempted the lock"
        assert child.stdout.readline() == "blocked\n"
        assert marker.is_file() and not package.exists()
        return True

    def rebuild_written_manifest(argv: list[str], **kwargs: object) -> None:
        assert package.is_file() and marker.is_file()
        update(argv, **kwargs)

    monkeypatch.setattr(mime_icons, "_mark_pending", interleave)
    monkeypatch.setattr(mime_icons.subprocess, "run", rebuild_written_manifest)
    try:
        mime_icons.sync_mime_icons({"word": {_DOC: payload}})
        (child,) = children
        stdout, stderr = child.communicate(timeout=10)
        assert child.returncode == 0, stderr
        assert stdout == ""
    finally:
        for child in children:
            child.kill()
            child.wait()
    assert not marker.exists()
    assert len(calls) == 1


def test_missing_updater_does_not_install_overrides(
    xdg: tuple[Path, list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data, calls = xdg
    monkeypatch.setattr(mime_icons.shutil, "which", lambda _name: None)
    mime_icons.sync_mime_icons({"word": {_DOC: _png(32)}})
    assert not data.exists()
    assert not calls
    assert "update-mime-database is unavailable" in caplog.text
