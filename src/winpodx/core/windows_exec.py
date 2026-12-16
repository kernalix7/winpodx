# SPDX-License-Identifier: MIT
r"""Execute PowerShell inside the Windows guest via FreeRDP RemoteApp.

Why this module exists
======================

``podman exec winpodx-windows ...`` runs inside the **Linux container**
that hosts QEMU, not in the **Windows VM** running inside QEMU. The
Linux container has no ``powershell.exe`` on $PATH, so any host-side
attempt to push registry / service / NIC changes via ``podman exec``
fails with rc=127. This bit v0.1.9.1, v0.1.9.2, and v0.1.9.3 — the
runtime apply functions appeared to succeed because they only logged
warnings on rc!=0 instead of raising. kernalix7 reported the silent-
fail symptom on 2026-04-26.

The reliable channel for actually-running-in-Windows commands is the
same RemoteApp launch path winpodx already uses to start Word, Excel,
etc.: launch ``powershell.exe`` as a RemoteApp via FreeRDP, have it
read its script body from the host-shared ``\\tsclient\home`` directory
(already mounted via ``+home-drive``), write its result back to that
same share, then exit so the RemoteApp window closes.

Cost
----

- ~5-10 seconds per call (RDP handshake + auth + script + disconnect).
- Brief PowerShell window flash unless the payload is wrapped in
  ``-WindowStyle Hidden`` (we do).
- Requires the configured RDP password to actually match the Windows
  guest's; if password rotation has been silently failing for months
  (which it has — same root cause: ``_change_windows_password`` also
  used podman exec), the first call here will fail with auth error and
  the user will need to manually sync.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import textwrap
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from winpodx.core.config import Config
from winpodx.core.rdp import find_freerdp
from winpodx.utils.paths import data_dir

log = logging.getLogger(__name__)

# Byte ceilings for the guest-written result and progress files (RS-01 /
# CWE-400). Both are read off the tsclient share, so a hostile guest could
# otherwise grow them without bound and make the host allocate the whole
# file before utf-8-sig decoding. The result JSON is normally kilobytes;
# progress lines are tiny and only ever consumed best-effort.
_RESULT_FILE_LIMIT = 64 * 1024 * 1024  # 64 MiB
_PROGRESS_FILE_LIMIT = 4 * 1024 * 1024  # 4 MiB


class WindowsExecError(RuntimeError):
    """Raised when a Windows-guest PowerShell exec attempt fails to even
    return a parseable result.

    Distinct from a non-zero ``rc`` inside ``WindowsExecResult``: this
    means the channel itself broke (FreeRDP missing / auth failed /
    timeout / no result file written) rather than the script just
    exiting with a failure code.
    """


@dataclass
class WindowsExecResult:
    rc: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


def run_via_transport(
    cfg,
    payload: str,
    *,
    description: str = "winpodx-exec",
    timeout: int = 60,
):
    """Run *payload* in the guest via the best available transport.

    Tries the v0.3.0 HTTP agent first (CreateNoWindow=$true child PS, no
    user-visible flash) and falls back to FreeRDP RemoteApp ``run_in_windows``
    when the agent isn't reachable. Mirrors the contract of ``run_in_windows``
    so existing callers can swap one for the other without changing their
    error-handling shape — TransportError is mapped to ``WindowsExecError``
    on the way out.

    Use this for any host->guest payload that the user shouldn't see flash
    on the screen. The legacy ``run_in_windows`` is now reserved for paths
    that explicitly need FreeRDP (rotation's password recovery, debug
    probes, etc.).
    """
    from winpodx.core.transport.policy import agent_required

    # Imported lazily so a lightweight subprocess path stays import-cheap.
    try:
        from winpodx.core.transport import TransportError, dispatch
    except Exception as e:  # noqa: BLE001 — transport module optional at import time
        if agent_required():
            raise WindowsExecError(f"agent transport required but unavailable: {e}") from e
        return run_in_windows(cfg, payload, description=description, timeout=timeout)

    try:
        transport = dispatch(cfg)
    except Exception as e:  # noqa: BLE001 — degrade to FreeRDP
        if agent_required():
            raise WindowsExecError(f"agent transport required but unavailable: {e}") from e
        log.warning("FreeRDP-fallback: dispatch raised for %r (%s); using FreeRDP", description, e)
        return run_in_windows(cfg, payload, description=description, timeout=timeout)

    if transport is None or transport.name != "agent":
        if agent_required():
            raise WindowsExecError("agent transport required but not selected")
        # dispatch() already logged the agent-unavailable reason at WARNING;
        # add the op name so the log shows WHICH host->guest call fell back.
        log.warning("FreeRDP-fallback: %r ran over FreeRDP (agent not selected)", description)
        return run_in_windows(cfg, payload, description=description, timeout=timeout)

    try:
        result = transport.exec(payload, timeout=timeout, description=description)
    except TransportError as e:
        raise WindowsExecError(str(e)) from e
    return WindowsExecResult(rc=result.rc, stdout=result.stdout, stderr=result.stderr)


def _read_progress_text(path: Path) -> str:
    """Best-effort bounded read of the guest progress tail file.

    Reads at most ``_PROGRESS_FILE_LIMIT`` bytes, so a runaway or hostile
    guest cannot make the host allocate an unbounded buffer (RS-01). The
    utf-8-sig decode still consumes PowerShell's BOM; ``errors="replace"``
    keeps the tail usable when the byte cap splits a multi-byte character.
    Used by both the streaming loop and the final drain.
    """
    with path.open("rb") as fh:
        data = fh.read(_PROGRESS_FILE_LIMIT)
    return data.decode("utf-8-sig", errors="replace")


def run_in_windows(
    cfg: Config,
    payload: str,
    *,
    timeout: int = 60,
    description: str = "winpodx-exec",
    progress_callback: Callable[[str], None] | None = None,
) -> WindowsExecResult:
    r"""Run ``payload`` (PowerShell source) inside the Windows guest.

    The payload is wrapped to capture stdout / stderr / rc and write a
    JSON result file under ``data_dir() / "windows-exec" /``. The wrapper
    is written as a ``.ps1`` and FreeRDP launches PowerShell as a
    RemoteApp pointing at it via the ``\\tsclient\home`` redirection.

    ``description`` becomes the file stem so concurrent / sequential
    callers can disambiguate temp files. Avoid characters that aren't
    safe in a filename — caller is trusted, no validation here.

    Raises ``WindowsExecError`` when the channel itself fails (FreeRDP
    missing, auth fail, timeout, no result file). Returns
    ``WindowsExecResult`` with the script's own rc otherwise — caller
    inspects ``.ok`` / ``.rc`` to decide success.
    """
    from winpodx.core.transport.policy import agent_required

    if agent_required():
        raise WindowsExecError("agent transport required; FreeRDP command execution disabled")

    found = find_freerdp()
    if found is None:
        raise WindowsExecError("FreeRDP not found on $PATH")
    binary, _flavor = found

    if not cfg.rdp.password:
        raise WindowsExecError("RDP password not set in config — cannot authenticate")

    work_dir = data_dir() / "windows-exec"
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(work_dir, 0o700)
    script_path = work_dir / f"{description}.ps1"
    result_path = work_dir / f"{description}-result.json"
    progress_path = work_dir / f"{description}-progress.log"

    home = Path.home().resolve()
    try:
        rel_script = script_path.resolve().relative_to(home)
        rel_result = result_path.resolve().relative_to(home)
        rel_progress = progress_path.resolve().relative_to(home)
    except ValueError as e:
        raise WindowsExecError(
            f"work paths must be under $HOME for tsclient redirection: {e}"
        ) from e

    win_script_unc = "\\\\tsclient\\home\\" + str(rel_script).replace("/", "\\")
    win_result_unc = "\\\\tsclient\\home\\" + str(rel_result).replace("/", "\\")
    win_progress_unc = "\\\\tsclient\\home\\" + str(rel_progress).replace("/", "\\")

    # v0.2.0 streaming: when progress_callback is supplied the wrapper
    # exports $Global:WinpodxProgressFile pointing at a tsclient-shared
    # path. Payloads that opt in (e.g. discover_apps.ps1) can call
    # ``Write-WinpodxProgress 'message'`` and the host main thread will
    # tail the file while the FreeRDP subprocess runs in a worker.
    indented_payload = textwrap.indent(payload.rstrip(), "                ")
    safe_result_path = win_result_unc.replace("'", "''")
    safe_progress_path = win_progress_unc.replace("'", "''")
    wrapper = textwrap.dedent(
        f"""\
        $ErrorActionPreference = 'Continue'
        # v0.2.0: optional streaming progress channel — payloads write
        # one line per progress event via Write-WinpodxProgress; host
        # tails the file and surfaces lines to the caller.
        $Global:WinpodxProgressFile = '{safe_progress_path}'
        function Write-WinpodxProgress($msg) {{
            try {{
                Add-Content -Path $Global:WinpodxProgressFile `
                    -Value $msg -Encoding utf8 -ErrorAction SilentlyContinue
            }} catch {{}}
        }}
        $rc = 0
        $stdout = ''
        $stderr = ''
        try {{
            $stdout = & {{
{indented_payload}
            }} 2>&1 | Out-String
            if ($null -ne $LASTEXITCODE) {{
                $rc = $LASTEXITCODE
            }}
        }} catch {{
            $rc = 1
            $stderr = $_.Exception.Message
        }}
        $payload = @{{rc=$rc; stdout=$stdout; stderr=$stderr}} | ConvertTo-Json -Compress
        # -Force lets us overwrite stale results from prior runs.
        $payload | Out-File -FilePath '{safe_result_path}' -Encoding utf8 -Force
        exit $rc
        """
    )
    script_path.write_text(wrapper, encoding="utf-8")
    os.chmod(script_path, 0o600)
    result_path.unlink(missing_ok=True)
    progress_path.unlink(missing_ok=True)
    if progress_callback is not None:
        # Pre-create the file so the host's tail thread doesn't race the
        # guest's first Add-Content (which creates it lazily).
        progress_path.write_text("", encoding="utf-8")

    # FreeRDP RemoteApp invocation. -WindowStyle Hidden keeps the PS
    # window from flashing; `cmd:` value is a single string passed as
    # PowerShell's command-line args.
    ps_args = f'-WindowStyle Hidden -NoProfile -ExecutionPolicy Bypass -File "{win_script_unc}"'
    app_arg = f"/app:program:powershell.exe,name:{description},cmd:{ps_args}"

    # Split a flatpak-style binary like "flatpak run com.freerdp.FreeRDP".
    cmd_parts = shlex.split(binary) if " " in binary else [binary]
    cmd_parts += [
        f"/v:{cfg.rdp.ip}:{cfg.rdp.port}",
        f"/u:{cfg.rdp.user}",
        f"/p:{cfg.rdp.password}",
        "+home-drive",
        "/sec:tls",
        "/cert:ignore",
        # #694 (notnotno, Fedora Kinoite / FreeRDP 3.27 / KDE XWayland): this
        # exec/discovery RemoteApp is headless — it runs a PowerShell script and
        # writes a result file, the window is never shown. But FreeRDP's default
        # GFX pipeline still tries to map a RAIL surface, and on XWayland that
        # fails ("xf_MapWindowForSurface: function not implemented"), aborting
        # the session with no result file (surfaces as "Discovery channel
        # failure ... FreeRDP rc=12"). GFX buys nothing on a headless exec, so
        # disable it and fall back to the legacy GDI path — same class of
        # workaround as #393/#661, applied unconditionally to this channel.
        "-gfx",
        app_arg,
    ]
    if cfg.rdp.domain:
        cmd_parts.append(f"/d:{cfg.rdp.domain}")

    try:
        if progress_callback is None:
            # Simple synchronous path — no streaming.
            proc = subprocess.run(
                cmd_parts,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        else:
            # v0.2.0 streaming: run FreeRDP in a worker and tail the
            # progress file in the main thread, dispatching each new
            # line to the callback. The progress file is read with
            # utf-8-sig so PowerShell's BOM (when present) is ignored.
            popen = subprocess.Popen(
                cmd_parts,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + timeout
            last_size = 0
            try:
                while popen.poll() is None:
                    if time.monotonic() > deadline:
                        popen.kill()
                        popen.wait(timeout=5)
                        raise WindowsExecError(
                            f"FreeRDP timed out after {timeout}s waiting for the script to complete"
                        )
                    try:
                        current = _read_progress_text(progress_path)
                    except OSError:
                        current = ""
                    if len(current) > last_size:
                        for raw_line in current[last_size:].splitlines():
                            line = raw_line.strip()
                            if line:
                                try:
                                    progress_callback(line)
                                except Exception:  # noqa: BLE001
                                    log.debug("progress_callback raised", exc_info=True)
                        last_size = len(current)
                    time.sleep(0.25)
            finally:
                if popen.poll() is None:
                    popen.kill()
                    popen.wait(timeout=5)
            stdout, stderr = popen.communicate()
            proc = subprocess.CompletedProcess(cmd_parts, popen.returncode, stdout, stderr)
            # One final progress drain after the worker exits.
            try:
                final = _read_progress_text(progress_path)
                if len(final) > last_size:
                    for raw_line in final[last_size:].splitlines():
                        line = raw_line.strip()
                        if line:
                            try:
                                progress_callback(line)
                            except Exception:  # noqa: BLE001
                                pass
            except OSError:
                pass
    except FileNotFoundError as e:
        raise WindowsExecError(f"FreeRDP binary vanished: {e}") from e
    except subprocess.TimeoutExpired:
        # TimeoutExpired includes the original argv, including /p:.
        raise WindowsExecError(
            f"FreeRDP timed out after {timeout}s waiting for the script to complete"
        ) from None
    finally:
        # Script + progress files are no longer needed; the result (if
        # any) is in the JSON.
        script_path.unlink(missing_ok=True)
        progress_path.unlink(missing_ok=True)

    if not result_path.exists():
        # Nothing landed — likely auth failure, FreeRDP couldn't connect,
        # or the +home-drive redirection didn't work. Surface the
        # FreeRDP stderr verbatim (truncated) so the user can debug.
        stderr_tail = (proc.stderr or "").strip()[-400:]
        raise WindowsExecError(
            f"No result file written (FreeRDP rc={proc.returncode}). stderr tail: {stderr_tail!r}"
        )

    try:
        # PowerShell's `Out-File -Encoding utf8` writes a UTF-8 BOM (the
        # 5.1 / Windows-PowerShell behavior; PS Core 7+ doesn't). Use
        # `utf-8-sig` so the BOM is consumed transparently. v0.1.9.5
        # caught this — kernalix7's apply-fixes returned "result file
        # unparseable: Unexpected UTF-8 BOM" when the wrapper actually
        # *had* succeeded.
        with result_path.open("rb") as fh:
            raw_bytes = fh.read(_RESULT_FILE_LIMIT + 1)
        if len(raw_bytes) > _RESULT_FILE_LIMIT:
            raise WindowsExecError(f"result file exceeds {_RESULT_FILE_LIMIT}-byte limit")
        raw = raw_bytes.decode("utf-8-sig")
        data = json.loads(raw)
    except (json.JSONDecodeError, OSError) as e:
        raise WindowsExecError(f"result file unparseable: {e}") from e
    finally:
        result_path.unlink(missing_ok=True)

    return WindowsExecResult(
        rc=int(data.get("rc", 0)),
        stdout=str(data.get("stdout", "")),
        stderr=str(data.get("stderr", "")),
    )


# Local fallback noqa-suppress for `shutil` import when tests stub it out.
_ = shutil
