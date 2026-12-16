# SPDX-License-Identifier: MIT
from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

_RECIPE = Path(__file__).resolve().parents[1] / "packaging" / "freerdp"


@pytest.mark.parametrize("fingerprint_kind", ["current", "legacy", "legacy_changed", "unknown"])
def test_upgrade_reuses_only_the_compatible_patched_client(tmp_path, fingerprint_kind):
    recipe = _RECIPE
    if fingerprint_kind == "legacy_changed":
        recipe = tmp_path / "changed recipe"
        shutil.copytree(_RECIPE, recipe)
        patch = recipe / "3.34.1-sdl-3.4.22-events.patch"
        before = patch.read_text()
        changed = before.replace("SDL_VERSION_ATLEAST(3, 5, 0)", "SDL_VERSION_ATLEAST(3, 6, 0)")
        assert changed != before
        patch.write_text(changed)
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
    sources = [recipe / "build.sh"] + [
        recipe / f"3.34.1-{patch}.patch"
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
    legacy = "a0b7de5a7682e6c1216bfdaa73f89765fc0214d822ac9752f73a5b59fdaea37c"
    previous_digest = {
        "current": digest,
        "legacy": legacy,
        "legacy_changed": legacy,
        "unknown": "old-recipe",
    }[fingerprint_kind]
    (previous / "recipe.sha256").write_text(previous_digest + "\n")
    shutil.copyfile(recipe / "LICENSE", previous / "LICENSE")
    result = subprocess.run(
        ["bash", str(recipe / "build.sh"), str(target), str(previous), "--reuse-only"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    valid = fingerprint_kind in {"current", "legacy"}
    assert (result.returncode == 0) == valid, result.stderr
    assert (previous / "recipe.sha256").read_text() == previous_digest + "\n"
    assert not (previous / "NOTICE").exists()
    if valid:
        assert (target / "bin/sdl3-freerdp").read_bytes() == binary.read_bytes()
        assert (target / "recipe.sha256").read_text() == digest + "\n"
        assert (target / "LICENSE").read_bytes() == (previous / "LICENSE").read_bytes()
        if fingerprint_kind == "legacy":
            notice = (target / "NOTICE").read_text()
            assert "Armin Novak" in notice
            assert "client/SDL/SDL3/sdl_utils.cpp" in notice
    else:
        assert not target.exists()


@pytest.mark.parametrize(
    ("os_release_text", "required_packages"),
    [
        ("ID=cachyos\nID_LIKE=arch\n", {"base-devel", "sdl3", "sdl3_ttf"}),
        (
            'ID=zorin\nID_LIKE="ubuntu debian"\n',
            {"build-essential", "libsdl3-dev", "libsdl3-ttf-dev"},
        ),
        (
            "ID=opensuse-tumbleweed\nID_LIKE=suse\n",
            {"SDL3-devel", "SDL3_ttf-devel", "ffmpeg-devel"},
        ),
        ("ID=unknown\nID_LIKE=rhel\n", set()),
        ("ID=arch\n", {"base-devel", "sdl3", "sdl3_ttf"}),
    ],
)
def test_managed_sdl_installs_distro_family_build_dependencies(
    tmp_path, os_release_text, required_packages
):
    installer = (_RECIPE.parents[1] / "install.sh").read_text()
    definitions = "\n".join(
        f"\n{name}() {{" + installer.split(f"\n{name}() {{", 1)[1].split("\n}", 1)[0] + "\n}"
        for name in ("detect_distro", "freerdp_package_family", "prepare_managed_sdl")
    )
    os_release = tmp_path / "os-release"
    os_release.write_text(os_release_text)
    recipe = tmp_path / "packaging" / "freerdp" / "build.sh"
    recipe.parent.mkdir(parents=True)
    recipe.touch()
    harness = f"""
        set -eu
        unset ID ID_LIKE
        WORK_DIR=$2
        WORK_VENV_DIR=$2/staged VENV_DIR=$2/old WINPODX_SKIP_DEPS= INTERACTIVE=false
        wants_sdl_rail() {{ return 0; }}
        bash() {{ return 1; }}
        command() {{ return 1; }}
        log() {{ :; }}
        warn() {{ :; }}
        install_named_pkg() {{ printf '%s\\n' "$@"; }}
        {definitions}
        read -r DISTRO DISTRO_LIKE < <(detect_distro "$1")
        prepare_managed_sdl
    """
    result = subprocess.run(
        ["bash", "-c", harness, "installer-test", str(os_release), str(tmp_path)],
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
