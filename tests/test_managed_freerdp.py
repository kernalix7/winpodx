# SPDX-License-Identifier: MIT
from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

_RECIPE = Path(__file__).resolve().parents[1] / "packaging" / "freerdp"


@pytest.mark.parametrize("valid", [True, False])
def test_upgrade_reuses_only_the_compatible_patched_client(tmp_path, valid):
    previous = tmp_path / "previous venv" / "share/winpodx/freerdp"
    target = tmp_path / "staged venv" / "share/winpodx/freerdp"
    binary = previous / "bin/sdl3-freerdp"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        f"#!{shutil.which('bash')}\n"
        'test "$1" = /buildconfig || exit 1\n'
        "printf 'FreeRDP version 3.34.1\\nWITH_CLIENT_SDL3=ON WITH_WAYLAND=ON\\n'\n"
    )
    binary.chmod(0o755)
    sources = [_RECIPE / "build.sh"] + [
        _RECIPE / f"3.34.1-{patch}.patch"
        for patch in (
            "sdl-3.4.22-events",
            "window-style-promotion",
            "window-app-id-map",
            "window-owner-refresh",
            "window-app-id-retry",
        )
    ]
    hashes = "".join(hashlib.sha256(p.read_bytes()).hexdigest() + "\n" for p in sources)
    digest = hashlib.sha256(hashes.encode()).hexdigest()
    (previous / "recipe.sha256").write_text((digest if valid else "old-recipe") + "\n")
    result = subprocess.run(
        ["bash", str(_RECIPE / "build.sh"), str(target), str(previous), "--reuse-only"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) == valid, result.stderr
    assert previous.is_dir()
    if valid:
        assert (target / "bin/sdl3-freerdp").read_bytes() == binary.read_bytes()
        assert (target / "recipe.sha256").read_text() == digest + "\n"
    else:
        assert not target.exists()
