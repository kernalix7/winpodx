# SPDX-License-Identifier: MIT
"""Sanity checks for scripts/windows/discover_apps.ps1.

The .ps1 runs inside the Windows guest, so CI can't exercise it end to end.
These checks (a) pwsh-AST-parse it when pwsh is on PATH (CI has it; skipped on
the dev box) so a syntax error in the guest script can't merge silently, and
(b) statically assert the #581 Start-Menu-only scan invariants the host relies
on (the literal sentinel the host patches, and that the two legacy-only sources
are gated behind the full-scan switch).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DISCOVER_PS1 = REPO_ROOT / "scripts" / "windows" / "discover_apps.ps1"


@pytest.fixture(scope="module")
def discover_source() -> str:
    assert DISCOVER_PS1.is_file(), f"discover_apps.ps1 missing at {DISCOVER_PS1}"
    return DISCOVER_PS1.read_text(encoding="utf-8")


def test_discover_apps_ps1_exists():
    assert DISCOVER_PS1.is_file()


def test_discover_apps_ps1_pwsh_parse():
    """If pwsh is on PATH, the script must parse without errors."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh not installed on this host")
    cmd = [
        pwsh,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        (
            "$errors = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{DISCOVER_PS1}', "
            "[ref]$null, [ref]$errors); "
            "if ($errors -and $errors.Count -gt 0) { "
            "  $errors | ForEach-Object { Write-Error $_.ToString() }; exit 1 "
            "}"
        ),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (
        f"pwsh parse failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    )


def test_host_patch_sentinel_is_present_and_unique(discover_source: str):
    """The host flips this exact literal to enable full_app_scan (#581); if it
    drifts or duplicates, the one-shot replace in core.discovery silently
    no-ops or patches the wrong line."""
    assert discover_source.count("$WinpodxFullScan = $false") == 1


def test_document_icons_opt_in_sentinel(discover_source: str):
    assert discover_source.count("$WinpodxMimeIcons = $false") == 1


def test_document_icon_location_parsing():
    """Exercise PowerShell's projection of literal icon locations without registry or I/O."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh not installed on this host")
    script = r"""
$ErrorActionPreference = 'Stop'
$MAX_PATH_LEN = 1024
$ast = [System.Management.Automation.Language.Parser]::ParseFile('__PATH__', [ref]$null, [ref]$null)
foreach ($name in 'Get-DocumentIconLocation', 'Test-LocalIconPath') {
    $definition = $ast.Find({ param($node) $node.Name -eq $name -and
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)
    . ([scriptblock]::Create($definition.Extent.Text))
}
$env:WINPODX_TEST_ICON_ROOT = 'C:\folder, with spaces'
$indexed = Get-DocumentIconLocation ' "%WINPODX_TEST_ICON_ROOT%\resource.dll" , -102 '
if ($indexed.Path -cne 'C:\folder, with spaces\resource.dll' -or $indexed.Index -ne -102) {
    throw 'Did not parse quoted, expanded path with a negative resource ID'
}
$exe = Get-DocumentIconLocation 'C:/apps/viewer.exe,11'
if ($exe.Path -cne 'C:\apps\viewer.exe' -or $exe.Index -ne 11) {
    throw 'Did not parse indexed executable'
}
$ico = Get-DocumentIconLocation 'C:\assets\document.ico'
if ($ico.Path -cne 'C:\assets\document.ico' -or $ico.Index -ne 0) {
    throw 'Did not accept a standalone ICO'
}
foreach ($invalid in '%1', '\\server\share\icon.ico', '\\?\C:\icon.ico',
        'C:relative.ico', 'C:\..\icon.dll', 'C:\CON\icon.dll', 'C:\x.dll:stream.ico',
        'C:\icon.dll,2147483648', '"C:\icon.dll" -flag', 'https://example.org/icon.ico') {
    if (Get-DocumentIconLocation $invalid) { throw "Accepted invalid location: $invalid" }
}
""".replace("__PATH__", str(DISCOVER_PS1).replace("'", "''"))
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_legacy_sources_are_gated_behind_full_scan(discover_source: str):
    """App Paths (Source 1) and choco/scoop shims (Source 4) must only run in
    full-scan mode, else the default would still flood the menu."""
    assert "if ($WinpodxFullScan) {" in discover_source
    # both legacy-only sources carry the closing marker comment
    assert "end if ($WinpodxFullScan) -- Source 1" in discover_source
    assert "end if ($WinpodxFullScan) -- Source 4" in discover_source


def test_url_scheme_harvest_functions_present(discover_source: str):
    """#421/#694: the URL-scheme harvest mirrors the file-ext harvest -- guard
    that the three functions + both emit sites exist so a refactor can't quietly
    drop the guest side of the feature."""
    for fn in ("function Add-SchemeTo", "function Build-SchemeMap", "function Get-AppUrlSchemes"):
        assert fn in discover_source, f"missing {fn}"
    # emitted from both the Win32 (Get-AppUrlSchemes) and UWP (windows.protocol) paths
    assert "Get-AppUrlSchemes $path" in discover_source
    assert "windows\\.protocol" in discover_source
    assert discover_source.count("url_schemes   = @(") == 2


def test_uwp_gated_by_startapps_in_default_mode(discover_source: str):
    """Default mode keeps only UWP apps whose AUMID is in Get-StartApps, with
    an empty-set fallback so we never hide every UWP app."""
    assert "$startAppNames.ContainsKey($aumid)" in discover_source
    assert "$startAppNames.Count -gt 0" in discover_source


def test_param_block_stays_first_statement(discover_source: str):
    """The host patches a body line (not a prepend) precisely because `param`
    must remain the first statement; guard that nothing crept in before it."""
    lines = [
        ln.strip()
        for ln in discover_source.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    assert lines[0].startswith("[CmdletBinding()]") or lines[0].startswith("param(")


def test_association_harvest_avoids_registry_provider(discover_source: str):
    associations = discover_source.split("function Resolve-Identity {", 1)[1].split(
        "function Get-AppExtensions {", 1
    )[0]
    associations += discover_source.split("function Build-SchemeMap {", 1)[1].split(
        "function Get-AppUrlSchemes {", 1
    )[0]
    assert "[Microsoft.Win32.Registry]::CurrentUser" in discover_source
    assert "[Microsoft.Win32.Registry]::LocalMachine" in discover_source
    assert ".OpenSubKey(" in discover_source
    assert ".GetSubKeyNames()" in discover_source
    assert ".GetValueNames()" in discover_source
    assert ".GetValue(" in discover_source
    assert ".Dispose()" in discover_source
    for provider_call in ("Get-ItemProperty", "Get-ChildItem", "Test-Path", "Join-Path"):
        assert provider_call not in associations


def test_association_harvest_retains_sources_and_identity_union(discover_source: str):
    associations = discover_source.split("function Resolve-Identity {", 1)[1].split(
        "function Get-AppUrlSchemes {", 1
    )[0]
    for registry_path in (
        "FileExts",
        "UrlAssociations",
        "RegisteredApplications",
        "FileAssociations",
        "SupportedTypes",
        "UserChoice",
        "AppUserModelID",
        "shell\\open\\command",
    ):
        assert registry_path in associations
    assert '"aumid:$aumid"' in associations
    assert '"exe:"' in associations
    assert "WinpodxIdCache[$ProgId]" in associations
    assert "WinpodxSchemeDeny.Contains($s)" in associations
    assert "Get-AppExtensions $path" in discover_source
    assert "Get-AppUrlSchemes $path" in discover_source
