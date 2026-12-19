# SPDX-License-Identifier: MIT
"""Release payload contracts for the 0.12.0 wheel, sdist, and source-copy routes.

Locks the shipping-audit repairs so a regression cannot silently re-drop the
QEMU disguise recipe from installed formats, lose the aggregate notices on the
local source-copy route, or re-ship dev/CI helpers and shim rebuild sources as
wheel runtime payload:

- the five QEMU disguise recipe sources ship in the wheel (never a patched
  QEMU binary or container image) so ``winpodx disguise build-image`` works
  from an installed copy, while every rebuild source stays in the sdist;
- guest scripts ship without ``scripts/ci`` / ``gen_web_i18n.py``; the shim's
  prebuilt binaries and every notice keep shipping while its Rust rebuild
  sources stay wheel-excluded;
- ``install.sh``'s local source-copy route keeps ``THIRD_PARTY_LICENSES.md``
  and the recipe (only the recipe subdir of ``packaging/``, not every
  packaging channel);
- dependency floors select a compatible Pillow range per Python version
  and keep the Python 3.10 floor and stdlib-only core untouched;
- the Nix wrapper drops the removed libvirt backend and the raw ``cp`` that
  reintroduced wheel-excluded data, relying on the wheel's shared data.

Set ``WINPODX_PAYLOAD_WHEEL=/path/to/winpodx-*.whl`` to additionally verify a
real built wheel's inventory and the recipe resolver from a controlled prefix
outside this checkout. Set ``WINPODX_PAYLOAD_SDIST=/path/to/winpodx-*.tar.gz``
to check the source archive. Both are checked by the release build.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
import textwrap
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "install.sh"
FLAKE_NIX = ROOT / "flake.nix"

RECIPE_FILES = ("Dockerfile", "README.md", "patch-strings.sh", "ssdt-sensors.asl", "wsmt.asl")
# Never bundled in any shipped format: the disguise is built locally from the
# recipe, so a patched QEMU or container image must not appear anywhere.
RECIPE_FORBIDDEN_SUFFIXES = {".exe", ".img", ".qcow2", ".iso", ".tar", ".gz", ".zip", ".xz"}
SHIM = "config/oem/reverse-open/shim"
SHIM_REBUILD_SOURCES = (
    f"{SHIM}/.gitignore",
    f"{SHIM}/Cargo.toml",
    f"{SHIM}/Cargo.lock",
    f"{SHIM}/build.rs",
    f"{SHIM}/src/main.rs",
)
CI_SCRIPTS = (
    "scripts/ci/build_arch_package.sh",
    "scripts/ci/obs_check_shipping.py",
    "scripts/ci/validate_discover_dryrun.py",
    "scripts/ci/verify_versions.py",
)
WEB_GENERATOR = "scripts/gen_web_i18n.py"
DEV_SCRIPTS = (*CI_SCRIPTS, WEB_GENERATOR)
WHEEL = os.environ.get("WINPODX_PAYLOAD_WHEEL")
SDIST = os.environ.get("WINPODX_PAYLOAD_SDIST")


def _toml() -> dict:
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def pyproject() -> dict:
    return _toml()


@pytest.fixture(scope="module")
def shared_data(pyproject: dict) -> dict[str, str]:
    return pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["shared-data"]


@pytest.fixture(scope="module")
def wheel_excludes(pyproject: dict) -> list[str]:
    return pyproject["tool"]["hatch"]["build"]["targets"]["wheel"].get("exclude", [])


def _excluded(target: str, excludes: list[str]) -> bool:
    """Gitignore-style match of a wheel exclude pattern against a destination
    path, mirroring how hatchling matches shared-data files (by destination,
    i.e. ``share/winpodx/...``)."""
    for pattern in excludes:
        pat = pattern.rstrip("/")
        if pat.endswith("/**"):
            if target.startswith(pat[:-2] + "/"):
                return True
        elif target == pat or target.startswith(pat + "/"):
            return True
    return False


def _ships(rel: str, shared_data: dict[str, str], excludes: list[str]) -> bool:
    """True when a repo-relative file lands in the wheel via shared-data.

    Mirrors hatchling's shared-data selection: a mapped source ships the file
    unless a wheel exclude matches the destination path."""
    for source, dest in shared_data.items():
        if rel == source:
            target = dest
        elif rel.startswith(source.rstrip("/") + "/"):
            target = f"{dest}/{rel[len(source.rstrip('/')) + 1 :]}"
        else:
            continue
        if not _excluded(target, excludes):
            return True
    return False


def _repo_files(subdir: str) -> list[str]:
    base = ROOT / subdir
    return sorted(str(p.relative_to(ROOT)) for p in base.rglob("*") if p.is_file())


# ---- wheel payload: QEMU disguise recipe ----------------------------------


def test_wheel_maps_qemu_disguise_recipe(shared_data: dict[str, str]) -> None:
    # cli/disguise.py:_recipe_dir looks up bundle_dir()/packaging/qemu-disguise;
    # without this mapping the advertised local build capability needs a
    # source checkout (shipping-audit gap 1).
    assert shared_data.get("packaging/qemu-disguise") == "share/winpodx/packaging/qemu-disguise"


def test_qemu_recipe_payload_is_five_source_files() -> None:
    # The recipe is exactly the five build-recipe sources — never a patched
    # QEMU binary or container image in any shipped format.
    recipe = ROOT / "packaging" / "qemu-disguise"
    files = sorted(str(p.relative_to(recipe)) for p in recipe.rglob("*") if p.is_file())
    assert files == sorted(RECIPE_FILES)
    for path in recipe.rglob("*"):
        if path.is_file():
            assert path.suffix not in RECIPE_FORBIDDEN_SUFFIXES, f"binary/image in recipe: {path}"


# ---- wheel payload: guest scripts vs dev helpers --------------------------


def test_wheel_ships_guest_scripts_without_dev_helpers(
    shared_data: dict[str, str], wheel_excludes: list[str]
) -> None:
    # Every guest script must reach the wheel; the CI/website helpers are
    # rebuild/dev tooling and must stay out of the runtime payload.
    guest = _repo_files("scripts/windows")
    assert guest, "scripts/windows unexpectedly empty"
    for rel in guest:
        assert _ships(rel, shared_data, wheel_excludes), f"guest script dropped from wheel: {rel}"
    for rel in DEV_SCRIPTS:
        assert not _ships(rel, shared_data, wheel_excludes), (
            f"dev/CI helper must stay out of the wheel: {rel}"
        )


# ---- wheel payload: shim binaries/notices vs rebuild sources --------------


def test_wheel_keeps_shim_binaries_and_notices(
    shared_data: dict[str, str], wheel_excludes: list[str]
) -> None:
    # The prebuilt shim + rcedit and every adjacent notice (LICENSE*, NOTICE*,
    # build-provenance*) must keep shipping; unknown future notice files must
    # not be caught by the rebuild-source exclusions.
    shipped = _repo_files(SHIM)
    assert shipped, "shim payload unexpectedly empty"
    names = {Path(rel).name for rel in shipped}
    assert "winpodx-reverse-open-shim.exe" in names
    assert "rcedit.exe" in names
    for rel in shipped:
        top = Path(rel).name
        keeps = rel.startswith(f"{SHIM}/bin/") or top.startswith(
            ("LICENSE", "NOTICE", "build-provenance")
        )
        if keeps:
            assert _ships(rel, shared_data, wheel_excludes), (
                f"shim payload dropped from wheel: {rel}"
            )


def test_wheel_excludes_shim_rebuild_sources(
    shared_data: dict[str, str], wheel_excludes: list[str]
) -> None:
    # The Rust rebuild sources stay sdist-only; the wheel ships the prebuilt
    # binary under shim/bin/ instead (shipping-audit runtime-bloat finding).
    for rel in SHIM_REBUILD_SOURCES:
        assert not _ships(rel, shared_data, wheel_excludes), (
            f"shim rebuild source must stay out of the wheel: {rel}"
        )


# ---- sdist: every rebuild source stays -------------------------------------


@pytest.mark.skipif(not SDIST, reason="set WINPODX_PAYLOAD_SDIST to a built source archive")
def test_built_sdist_inventory() -> None:
    with tarfile.open(SDIST, "r:gz") as archive:
        files = {member.name.split("/", 1)[1] for member in archive if member.isfile()}

    required = {
        "PKG-INFO",
        "pyproject.toml",
        "flake.nix",
        "flake.lock",
        "src/winpodx/cli/main.py",
        "src/winpodx/gui/fonts/LICENSE-Selawik.txt",
        "config/oem/install.bat",
        "data/org.winpodx.WinPodX.metainfo.xml",
        "data/winpodx-icon.svg",
        "data/winpodx.desktop",
        "data/winpodx.toml.example",
        "install.sh",
        "uninstall.sh",
        "debian/rules",
        "packaging/aur/PKGBUILD",
        "packaging/aur-git/PKGBUILD",
        "packaging/obs/_service",
        "packaging/rpm/winpodx.spec",
        "packaging/appimage/build.sh",
        "packaging/freerdp/build.sh",
        "packaging/scripts/postrm-common.sh",
        "LICENSE",
        "THIRD_PARTY_LICENSES.md",
        "CHANGELOG.md",
        "README.md",
        "docs/README.ko.md",
        "docs/images/demo.png",
        "docs/images/gui-applications.png",
        "docs/images/gui-dashboard.png",
        "tests/test_release_payload_contract.py",
        "tests/fixtures/dockur/record.json",
        ".github/workflows/appimage-publish.yml",
        ".github/workflows/arch-publish.yml",
        *CI_SCRIPTS,
        *(rel for rel in SHIM_REBUILD_SOURCES if not rel.endswith("/Cargo.lock")),
        f"{SHIM}/bin/licenses/provenance/Cargo.lock.txt",
        *(f"packaging/qemu-disguise/{name}" for name in RECIPE_FILES),
    }
    assert not (required - files)
    assert not {name for name in files if name.endswith(".log")}
    assert not {name for name in files if name.startswith(("web/", "notes/"))}
    assert WEB_GENERATOR not in files
    assert {name for name in files if name.startswith(".github/")} == {
        ".github/workflows/appimage-publish.yml",
        ".github/workflows/arch-publish.yml",
        ".github/workflows/obs-publish.yml",
    }


# ---- install.sh local source-copy route -----------------------------------


def _copy_from_local_body() -> str:
    text = INSTALL_SH.read_text(encoding="utf-8")
    match = re.search(r"^copy_from_local\(\) \{.*?^\}", text, re.DOTALL | re.MULTILINE)
    assert match, "copy_from_local() not found in install.sh"
    return match.group(0)


def _packaging_recipes(body: str) -> list[str]:
    loops = re.findall(r"for item in ([^;]+); do", body)
    recipes = [loop.split() for loop in loops if "qemu-disguise" in loop.split()]
    assert len(recipes) == 1, "copy_from_local packaging recipe loop not found"
    return recipes[0]


def test_copy_from_local_keeps_notices_and_recipes() -> None:
    # The --source / repo-rerun route must keep the aggregate notices and the
    # runtime recipes; without them the locally built install silently loses
    # the QEMU recipe (shipping-audit gap 2) or the managed FreeRDP client.
    body = _copy_from_local_body()
    assert "THIRD_PARTY_LICENSES.md" in body
    assert set(_packaging_recipes(body)) == {"qemu-disguise", "freerdp"}


def test_copy_from_local_copies_only_the_recipe_subdirs() -> None:
    # Only runtime recipes come across from packaging/ — the OBS/AUR/RPM/
    # AppImage channels are not runtime payload — and each lands at
    # packaging/<recipe> so the layout matches the wheel's shared data.
    body = _copy_from_local_body()
    items = re.search(r"for item in ([^;]+); do", body)
    assert items, "copy_from_local item loop not found"
    listed = [i.strip().strip('"') for i in items.group(1).split()]
    assert "packaging" not in listed, "copy_from_local must not copy all of packaging/"
    assert "packaging" not in _packaging_recipes(body)
    assert 'mkdir -p "$WORK_DIR/packaging"' in body
    assert 'cp -r "$src/packaging/$item" "$WORK_DIR/packaging/"' in body


# ---- package versions -----------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "arch_version", "rpm_version"),
    [
        ("v0.13.0", "0.13.0", "0.13.0"),
        ("v0.13.0rc1", "0.13.0rc1", "0.13.0~rc1"),
        ("v0.13.0-rc1", "0.13.0rc1", "0.13.0~rc1"),
        ("v0.13.0-beta2", "0.13.0beta2", "0.13.0~beta2"),
        ("v0.3.0-RTM1", "0.3.0", "0.3.0"),
        ("v0.2.0.11", "0.2.0.11", "0.2.0.11"),
        ("v0.13.0 invalid", None, None),
        ("v0.13.0\nextra", None, None),
        ("REL-v0.13.0", None, None),
    ],
)
def test_package_version_accepts_only_release_tags(tag, arch_version, rpm_version):
    script = str(ROOT / "scripts/ci/package_version.sh")
    for options, version in (([], arch_version), (["--rpm"], rpm_version)):
        result = subprocess.run(
            ["bash", script, *options, tag], check=False, capture_output=True, text=True
        )
        if version is None:
            assert result.returncode == 2
            assert not result.stdout
        else:
            assert result.returncode == 0
            assert result.stdout == version + "\n"

    if rpm_version is not None:
        service = ET.parse(ROOT / "packaging/obs/_service")
        patterns = service.findall(".//param[@name='versionrewrite-pattern']")
        replacements = service.findall(".//param[@name='versionrewrite-replacement']")
        obs_version = tag
        for pattern, replacement in zip(patterns, replacements, strict=True):
            assert pattern.text is not None and replacement.text is not None
            obs_version = re.sub(pattern.text, replacement.text, obs_version)
        assert obs_version == rpm_version


def test_rpm_prerelease_sorts_before_final():
    script = str(ROOT / "scripts/ci/package_version.sh")
    version = subprocess.check_output(["bash", script, "--rpm", "v0.13.0-rc1"], text=True).strip()
    # RPM's documented tilde rule applies even when RPM is not installed.
    assert version == "0.13.0~rc1"
    if rpm := shutil.which("rpm"):
        result = subprocess.check_output(
            [rpm, "--eval", f'%{{lua: print(rpm.vercmp("{version}", "0.13.0"))}}'], text=True
        )
        assert int(result.strip()) == -1


@pytest.mark.skipif(not shutil.which("jq"), reason="OBS release selection uses jq")
@pytest.mark.parametrize("has_stable_release", [True, False])
def test_obs_sweep_selects_newest_published_stable_application_release(
    tmp_path, has_stable_release
):
    workflow = (ROOT / ".github/workflows/obs-publish.yml").read_text(encoding="utf-8")
    step = workflow.split("- name: Resolve target tag", 1)[1].split("\n      - name:", 1)[0]
    script = textwrap.dedent(step.split("run: |\n", 1)[1])

    def release(tag, day, *, prerelease=False, draft=False):
        return {
            "tag_name": tag,
            "published_at": f"2026-12-{day:02}T00:00:00Z" if not draft else None,
            "prerelease": prerelease,
            "draft": draft,
        }

    pages = [
        [
            release("appimage-runtime-fedfad51", 19, prerelease=True),
            release("v0.15.0", 18, prerelease=True),
            release("v0.14.0-rc1", 17),
            release("v0.14.0", 16, draft=True),
        ],
        [],
    ]
    if has_stable_release:
        pages[0].append(release("v0.12.0", 1))
        pages[1].append(release("v0.13.0", 15))
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/bash\n"
        '[[ "$*" == "api --paginate --slurp repos/owner/repo/releases?per_page=100" ]] || exit 1\n'
        "printf '%s\\n' \"$RELEASE_PAGES\"\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-ec", script],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_EVENT_NAME": "schedule",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_OUTPUT": str(output),
            "RELEASE_PAGES": json.dumps(pages),
        },
        check=True,
    )
    expected = "tag=v0.13.0\nversion=0.13.0\nskip=false\n" if has_stable_release else "skip=true\n"
    assert output.read_text(encoding="utf-8") == expected


# ---- dependency floors -----------------------------------------------------


def _find_requirement(raw: list[str], name: str) -> Requirement:
    for entry in raw:
        req = Requirement(entry)
        if req.name.lower() == name.lower():
            return req
    pytest.fail(f"{name} not found in {raw}")


def test_dependency_floors_match_0_12_resolution(pyproject: dict) -> None:
    extras = pyproject["project"]["optional-dependencies"]
    for extra in ("reverse-open", "dev"):
        requirements = [Requirement(entry) for entry in extras[extra]]
        pillow = [req for req in requirements if req.name.lower() == "pillow"]
        for python_version, spec in (("3.10", ">=12.3,<13"), ("3.11", ">=13,<14")):
            env = {"python_version": python_version, "python_full_version": f"{python_version}.0"}
            active = [req.specifier for req in pillow if not req.marker or req.marker.evaluate(env)]
            assert active == [SpecifierSet(spec)], f"{extra}, Python {python_version}: {active}"
    cairosvg = _find_requirement(extras["reverse-open"], "cairosvg")
    assert cairosvg.specifier == SpecifierSet(">=2.9,<3"), f"reverse-open: {cairosvg}"
    pytest_req = _find_requirement(extras["dev"], "pytest")
    assert pytest_req.specifier == SpecifierSet(">=9.0.3,<10"), f"dev: {pytest_req}"


def test_python_floor_and_stdlib_core_unchanged(pyproject: dict) -> None:
    # Python 3.10 stays the floor and the core stays stdlib-only (tomli is the
    # sole dependency, marker-gated to Python < 3.11).
    assert pyproject["project"]["requires-python"] == ">=3.10"
    core = pyproject["project"]["dependencies"]
    assert len(core) == 1, f"core must stay stdlib-only: {core}"
    req = Requirement(core[0])
    assert req.name == "tomli"
    assert req.marker is not None
    marker = str(req.marker)
    assert "python_version" in marker and "3.11" in marker


# ---- flake.nix wrapper -----------------------------------------------------


def test_flake_drops_removed_libvirt_backend() -> None:
    # The libvirt backend was removed (podman/docker/manual only); the Nix
    # python dependency on it was dead closure weight (shipping-audit finding).
    assert "libvirt" not in FLAKE_NIX.read_text(encoding="utf-8")


def test_flake_relies_on_wheel_shared_data() -> None:
    # The raw postInstall `cp -r scripts config data` reintroduced the
    # wheel-excluded dev/CI payload; the wheel's shared data already installs
    # share/winpodx. The wrapper bundle path and runtime tools stay.
    text = FLAKE_NIX.read_text(encoding="utf-8")
    assert not re.search(r"^\s*postInstall\s*=", text, re.MULTILINE)
    assert "cp -r scripts config data" not in text
    assert "WINPODX_BUNDLE_DIR" in text
    assert '${placeholder "out"}/share/winpodx' in text
    for tool in ("freerdp", "iproute2", "libnotify", "podman", "podman-compose"):
        assert f"pkgs.{tool}" in text, f"runtime tool dropped from wrapper PATH: {tool}"


# ---- optional: real built wheel inventory + resolver ----------------------


def _wheel_share_names() -> list[str]:
    """share/winpodx/... paths from the built wheel's data payload."""
    with zipfile.ZipFile(WHEEL) as zf:
        names = []
        for member in zf.namelist():
            if ".data/data/" in member:
                names.append(member.split(".data/data/", 1)[1])
        return names


@pytest.mark.skipif(not WHEEL, reason="set WINPODX_PAYLOAD_WHEEL to a built wheel")
class TestBuiltWheelInventory:
    def test_logs_absent(self) -> None:
        with zipfile.ZipFile(WHEEL) as zf:
            assert not {name for name in zf.namelist() if name.endswith(".log")}

    def test_recipe_and_notices_ship(self) -> None:
        names = _wheel_share_names()
        for name in RECIPE_FILES:
            assert f"share/winpodx/packaging/qemu-disguise/{name}" in names
        assert "share/winpodx/THIRD_PARTY_LICENSES.md" in names

    def test_dev_helpers_and_shim_rebuild_sources_absent(self) -> None:
        names = _wheel_share_names()
        for rel in DEV_SCRIPTS:
            assert f"share/winpodx/{rel}" not in names, rel
        for rel in SHIM_REBUILD_SOURCES:
            assert f"share/winpodx/{rel}" not in names, rel
        assert not [n for n in names if n.startswith("share/winpodx/scripts/ci/")]

    def test_guest_scripts_and_shim_binaries_present(self) -> None:
        names = _wheel_share_names()
        for rel in _repo_files("scripts/windows"):
            assert f"share/winpodx/{rel}" in names, rel
        for rel in _repo_files(SHIM):
            if rel.startswith(f"{SHIM}/bin/"):
                assert f"share/winpodx/{rel}" in names, rel

    def test_recipe_resolver_from_controlled_prefix(self, monkeypatch, tmp_path) -> None:
        # Stage the wheel's share data at a controlled prefix and point bundle
        # resolution at it. The module's own ancestry is blanked to a fictional
        # root that cannot be a checkout ancestor — pytest's tmp_path can live
        # inside a real checkout (it did during the audit), and an ancestor's
        # packaging/qemu-disguise would leak in and mask a missing wheel
        # payload. _recipe_dir() must resolve the recipe from the installed
        # payload alone.
        import shutil

        from winpodx.cli import disguise
        from winpodx.utils import paths

        prefix = tmp_path / "controlled-prefix"
        extract = tmp_path / "wheel-extract"
        with zipfile.ZipFile(WHEEL) as zf:
            zf.extractall(extract)
        data_root = next(extract.glob("*.data/data/share/winpodx"))
        shutil.copytree(data_root, prefix / "share" / "winpodx")

        ctrl_lib = Path("/winpodx-payload-contract/lib/python/winpodx")
        monkeypatch.delenv("WINPODX_BUNDLE_DIR", raising=False)
        monkeypatch.setattr(paths, "__file__", str(ctrl_lib / "utils" / "paths.py"))
        monkeypatch.setattr(paths.sys, "prefix", str(prefix))
        monkeypatch.setattr(disguise, "__file__", str(ctrl_lib / "cli" / "disguise.py"))

        recipe = disguise._recipe_dir()
        assert recipe == prefix / "share" / "winpodx" / "packaging" / "qemu-disguise"
        assert (recipe / "Dockerfile").is_file()
