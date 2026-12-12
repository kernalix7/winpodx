# SPDX-License-Identifier: MIT
from __future__ import annotations

import hashlib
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
        "#!/bin/sh\n"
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


@pytest.mark.parametrize(
    ("distro", "distro_like", "required_packages"),
    [
        ("cachyos", "arch", {"base-devel", "sdl3", "sdl3_ttf"}),
        ("zorin", "ubuntu debian", {"build-essential", "libsdl3-dev", "libsdl3-ttf-dev"}),
        ("opensuse-tumbleweed", "suse", {"SDL3-devel", "SDL3_ttf-devel", "ffmpeg-devel"}),
        ("unknown", "rhel", set()),
    ],
)
def test_managed_sdl_installs_distro_family_build_dependencies(
    tmp_path, distro, distro_like, required_packages
):
    installer = (_RECIPE.parents[1] / "install.sh").read_text()
    functions = [
        installer.split(f"\n{name}() {{", 1)[1].split("\n}", 1)[0]
        for name in ("freerdp_package_family", "prepare_managed_sdl")
    ]
    definitions = "\n".join(
        f"{name}() {{{body}\n}}"
        for name, body in zip(("freerdp_package_family", "prepare_managed_sdl"), functions)
    )
    recipe = tmp_path / "packaging" / "freerdp" / "build.sh"
    recipe.parent.mkdir(parents=True)
    recipe.touch()
    harness = f"""
        set -eu
        DISTRO=$1 DISTRO_LIKE=$2 WORK_DIR=$3
        WORK_VENV_DIR=$3/staged VENV_DIR=$3/old WINPODX_SKIP_DEPS= INTERACTIVE=false
        wants_sdl_rail() {{ return 0; }}
        bash() {{ return 1; }}
        command() {{ return 1; }}
        log() {{ :; }}
        warn() {{ :; }}
        install_named_pkg() {{ printf '%s\\n' "$@"; }}
        {definitions}
        prepare_managed_sdl
    """
    result = subprocess.run(
        ["bash", "-c", harness, "installer-test", distro, distro_like, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    packages = set(result.stdout.splitlines())
    if required_packages:
        assert required_packages <= packages
    else:
        assert not packages
