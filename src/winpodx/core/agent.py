# SPDX-License-Identifier: MIT
"""Host-side HTTP client for the guest agent (agent-v2).

Complements ``config/oem/agent/agent.ps1`` running inside the Windows VM.
The guest binds an HTTP listener on ``127.0.0.1:8765``; both forwarding
chain legs (QEMU hostfwd via dockur ``USER_PORTS``, plus the compose
``ports:`` mapping) make that listener reachable from the host on the
same loopback port.

Phase 1 implements only ``GET /health`` (no auth) — the readiness
signal that gates everything downstream. ``health()`` responding is the
single, definitive proof that ``install.bat`` finished, ``rdprrap``
activated, and the agent could bind its listener.

Later phases will add ``/exec``, ``/events``, ``/apply``, ``/discover``.
The Phase 2+ surface area is sketched as helpers/exception types in
this module so callers don't churn between phases.

See ``docs/design/AGENT_V2_DESIGN.md`` for the full design.
"""

from __future__ import annotations

import base64
import errno
import json
import logging
import socket
from dataclasses import dataclass
from typing import Any, Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request

from winpodx.core.config import Config
from winpodx.utils.agent_token import token_path

log = logging.getLogger(__name__)


# Host-side single source of truth for the agent port. Everything Python that
# talks about the guest agent listener (compose port mapping, urlacl strings
# we push into the guest, /health probes) should derive from this constant
# rather than re-literal 8765. The guest side -- agent.ps1, install.bat,
# agent-keepalive.ps1, agent-respawn.ps1 -- carries its own literal and is
# documented as the paired second SoT (PowerShell can't import a Python
# constant). Changing the port means editing here AND those PS1/BAT files.
AGENT_PORT = 8765
_EXEC_RESPONSE_GRACE = 5.0

# Byte ceilings for guest agent replies (RS-01 / CWE-400). A compromised or
# spoofed guest could otherwise stream an unbounded body and make the host
# allocate it before the reply is ever validated. ``/health`` is a tiny status
# document so 64 KiB is already two orders of magnitude above normal; ``/exec``
# can legitimately carry large script output, so 64 MiB — matching the
# discovery stdout cap (``discovery.HARD_STDOUT_CAP``).
HEALTH_RESPONSE_LIMIT = 64 * 1024  # 64 KiB
EXEC_RESPONSE_LIMIT = 64 * 1024 * 1024  # 64 MiB


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Let urllib report the redirect as an HTTPError.


def _build_opener() -> urllib_request.OpenerDirector:
    # Talk directly to the configured agent; never forward its bearer credentials.
    return urllib_request.build_opener(urllib_request.ProxyHandler({}), _NoRedirect())


_OPENER = _build_opener()


class AgentError(RuntimeError):
    """Base class for all AgentClient failures."""


class AgentUnavailableError(AgentError):
    """Agent is unreachable: connection refused, timeout, 5xx, no token, etc.

    The host should treat this as "still booting" or "guest agent not yet
    up" and avoid firing speculative FreeRDP probes (anti-goal #3).
    """


class AgentRequestRejectedError(AgentUnavailableError):
    """The guest did not accept the request for execution."""


class AgentAuthError(AgentError):
    """Agent rejected the request with 401/403 — token mismatch or missing.

    Phase 1's ``/health`` is unauthenticated, so this is reserved for
    Phase 2+ endpoints. Defined now so callers don't need to change
    their except-clauses between phases.
    """


class AgentTimeoutError(AgentError):
    """Server accepted the request but didn't finish before the deadline.

    Distinct from ``AgentUnavailableError``'s connect-timeout case: the
    listener was up and replied with headers but the work itself
    exceeded the per-request budget.
    """


def _connection_rejected(error: object) -> bool:
    return isinstance(error, (ConnectionRefusedError, socket.gaierror)) or (
        isinstance(error, OSError)
        and error.errno in {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTDOWN, errno.EHOSTUNREACH}
    )


class _ReadableResponse(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


def _read_capped(resp: _ReadableResponse, limit: int, error_type: type[AgentError]) -> bytes:
    """Read a guest response body, refusing anything above ``limit`` bytes.

    Reads at most ``limit + 1`` bytes so an oversized reply is detected
    without draining the peer, then raises ``error_type`` before any
    decode or JSON parse happens (RS-01). Shared by ``health`` and
    ``exec``, which differ only in the ``AgentError`` subclass they
    surface.
    """
    raw = resp.read(limit + 1)
    if len(raw) > limit:
        raise error_type(f"agent response body exceeds {limit}-byte limit")
    return raw


@dataclass(frozen=True)
class ExecResult:
    """Outcome of a guest-side script execution via ``/exec``.

    Fields mirror the agent's JSON response (``rc``/``stdout``/``stderr``).
    Transport-level failures (channel down, auth, timeout) raise the
    matching ``Agent*Error`` instead of returning here.
    """

    rc: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


class AgentClient:
    """HTTP client for the guest agent.

    The agent host follows the *same* address RDP uses — ``cfg.rdp.ip`` — so
    it works on every backend without special-casing (#426). For
    podman/docker that's the default ``127.0.0.1`` (the container publishes
    ``8765`` to host loopback); for the ``manual`` backend pointed at a VM
    that isn't on loopback (e.g. a VMware guest at ``LTSC11P.local``) it's the
    VM's own address, where the agent actually listens — instead of the old
    hard-coded loopback, which left agent-backed features falling back to
    FreeRDP-only even though the agent was reachable.
    """

    # Loopback fallback, kept as a named constant for callers/tests that
    # reference the canonical default. The live base URL is derived per
    # instance from cfg.rdp.ip (see _default_base_url).
    DEFAULT_BASE_URL = f"http://127.0.0.1:{AGENT_PORT}"
    HEALTH_TIMEOUT = 5.0
    HEALTH_RESPONSE_LIMIT = HEALTH_RESPONSE_LIMIT
    EXEC_RESPONSE_LIMIT = EXEC_RESPONSE_LIMIT

    def __init__(
        self,
        cfg: Config,
        *,
        base_url: str | None = None,
        token: str | None = None,
        default_timeout: float = 30.0,
    ) -> None:
        self.cfg = cfg
        self.base_url = (base_url or self._default_base_url(cfg)).rstrip("/")
        self.default_timeout = default_timeout
        self._cached_token = token

    @staticmethod
    def _default_base_url(cfg: Config) -> str:
        """Agent base URL derived from ``cfg.rdp.ip`` (the VM address).

        Mirrors the RDP reachability check so the ``manual`` backend reaches
        the agent at the VM's address; podman/docker keep ``127.0.0.1`` since
        ``cfg.rdp.ip`` defaults to loopback there. The agent always listens on
        :data:`AGENT_PORT` — the host RDP port mapping doesn't apply to it.
        """
        host = (getattr(cfg.rdp, "ip", "") or "").strip() or "127.0.0.1"
        # Bracket a bare IPv6 literal so the URL stays valid.
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{AGENT_PORT}"

    def _token(self) -> str:
        """Return the bearer token, lazily loaded from the host token file.

        Raises ``AgentUnavailableError`` if the token file is missing or
        empty — without it the client cannot authenticate Phase 2+
        requests, so the agent is functionally unavailable.

        ``health()`` does not call this — Phase 1 ``/health`` is
        unauthenticated. Plumbed now for Phase 2.
        """
        if self._cached_token:
            return self._cached_token
        path = token_path()
        try:
            content = path.read_text(encoding="ascii").strip()
        except FileNotFoundError as e:
            raise AgentUnavailableError(f"agent token file missing: {path}") from e
        except OSError as e:
            raise AgentUnavailableError(f"cannot read agent token: {e}") from e
        if not content:
            raise AgentUnavailableError(f"agent token file is empty: {path}")
        self._cached_token = content
        return content

    def auth_ready(self) -> tuple[bool, str]:
        """Return whether authenticated endpoints can be used.

        This intentionally does not expose the token. It lets transport
        selection verify that /exec can authenticate after an unauthenticated
        /health succeeds.
        """
        try:
            self._token()
        except AgentUnavailableError as e:
            return False, str(e)
        return True, ""

    def _build_request(
        self,
        path: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        with_auth: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> urllib_request.Request:
        """Build a urllib Request for ``path`` against the configured base URL."""
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {"Accept": "application/json"}
        if with_auth:
            headers["Authorization"] = f"Bearer {self._token()}"
        if extra_headers:
            headers.update(extra_headers)
        return urllib_request.Request(url, data=body, headers=headers, method=method)

    def health(self) -> dict[str, Any]:
        """GET /health — the readiness signal. No auth, 2s timeout.

        Returns the parsed JSON status payload on 200. Raises
        ``AgentTimeoutError`` on timeout, ``AgentUnavailableError`` on
        connection-refused, 5xx, or non-JSON body. Callers should treat
        any exception as "agent not ready, do not fire FreeRDP probes"
        (anti-goal #3).
        """
        req = self._build_request("/health", method="GET", with_auth=False)
        try:
            with _OPENER.open(req, timeout=self.HEALTH_TIMEOUT) as resp:
                status = resp.status
                raw = _read_capped(resp, self.HEALTH_RESPONSE_LIMIT, AgentUnavailableError)
        except urllib_error.HTTPError as e:
            # 4xx (other than auth) and 5xx come back here.
            if e.code in (401, 403):
                raise AgentAuthError(f"/health returned {e.code}") from e
            raise AgentUnavailableError(f"/health returned HTTP {e.code}") from e
        except socket.timeout as e:
            raise AgentTimeoutError(f"/health timed out after {self.HEALTH_TIMEOUT}s") from e
        except urllib_error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise AgentTimeoutError(f"/health timed out after {self.HEALTH_TIMEOUT}s") from e
            raise AgentUnavailableError(f"/health unreachable: {e.reason}") from e
        except OSError as e:
            raise AgentUnavailableError(f"/health socket error: {e}") from e

        if status >= 500:
            raise AgentUnavailableError(f"/health returned HTTP {status}")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise AgentUnavailableError(f"/health returned non-JSON body: {e}") from e

    def exec(
        self,
        script: str,
        *,
        timeout: int = 60,
        response_timeout: float | None = None,
    ) -> ExecResult:
        """POST /exec — run ``script`` as PowerShell on the guest.

        ``script`` is the raw PowerShell source; this method base64-encodes
        it before sending. ``timeout`` is the guest's per-call execution
        budget in seconds; urllib waits for that server timeout plus a
        private five-second cleanup/response grace period before giving up.
        Set ``response_timeout`` to use a shorter caller-owned wait budget.
        A client-side socket timeout becomes ``AgentTimeoutError``.

        Returns ``ExecResult`` even when the script's rc is non-zero —
        that's a script-level outcome, not a transport-level error.

        Raises:
            AgentAuthError: 401/403 from the agent (token mismatch).
            AgentTimeoutError: client-side socket timeout while waiting.
            AgentUnavailableError: connect refused / 5xx / network error.
            AgentError: 200 with a body the client can't parse.
        """
        encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
        body = json.dumps({"script": encoded, "timeout_sec": timeout}).encode("utf-8")
        try:
            req = self._build_request(
                "/exec",
                method="POST",
                body=body,
                with_auth=True,
                extra_headers={"Content-Type": "application/json"},
            )
        except AgentUnavailableError as e:
            raise AgentRequestRejectedError(str(e)) from e
        urlopen_timeout = (
            float(timeout) + _EXEC_RESPONSE_GRACE if response_timeout is None else response_timeout
        )
        try:
            with _OPENER.open(req, timeout=urlopen_timeout) as resp:
                status = resp.status
                raw = _read_capped(resp, self.EXEC_RESPONSE_LIMIT, AgentError)
        except urllib_error.HTTPError as e:
            if e.code in (401, 403):
                raise AgentAuthError(f"/exec returned {e.code}") from e
            if 400 <= e.code < 500:
                raise AgentRequestRejectedError(f"/exec returned HTTP {e.code}") from e
            raise AgentUnavailableError(f"/exec returned HTTP {e.code}") from e
        except socket.timeout as e:
            raise AgentTimeoutError(f"/exec timed out after {urlopen_timeout}s") from e
        except urllib_error.URLError as e:
            # urllib wraps socket.timeout as URLError(reason=socket.timeout) on
            # some Python versions — disambiguate before falling through.
            if isinstance(e.reason, socket.timeout):
                raise AgentTimeoutError(f"/exec timed out after {urlopen_timeout}s") from e
            if _connection_rejected(e.reason):
                raise AgentRequestRejectedError(f"/exec unreachable: {e.reason}") from e
            raise AgentUnavailableError(f"/exec unreachable: {e.reason}") from e
        except OSError as e:
            if _connection_rejected(e):
                raise AgentRequestRejectedError(f"/exec unreachable: {e}") from e
            raise AgentUnavailableError(f"/exec socket error: {e}") from e

        if status >= 500:
            raise AgentUnavailableError(f"/exec returned HTTP {status}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise AgentError(f"/exec returned non-JSON body: {e}") from e

        # PowerShell's Start-Process -PassThru / WaitForExit can leave
        # $proc.ExitCode null even after a clean exit (kernalix7 hit this on
        # 2026-04-30). The agent has been patched to coerce that to 0, but
        # older agents already baked into existing pods still emit rc=null —
        # treat it as success rather than failing the whole apply, since
        # WaitForExit returning true means the process did terminate.
        rc_raw = payload.get("rc")
        if rc_raw is None:
            rc = 0
        else:
            try:
                rc = int(rc_raw)
            except (TypeError, ValueError) as e:
                raise AgentError(f"/exec response has non-integer rc: {rc_raw!r}") from e
        return ExecResult(
            rc=rc,
            stdout=str(payload.get("stdout", "")),
            stderr=str(payload.get("stderr", "")),
        )


def run_via_agent_or_freerdp(
    cfg: Config,
    script: str,
    *,
    description: str = "winpodx-exec",
    timeout: int = 60,
) -> Any:
    """Run ``script`` (PowerShell source) in the Windows guest.

    Phase 1: always falls back to the FreeRDP RemoteApp channel via
    ``windows_exec.run_in_windows``. The agent's ``/exec`` endpoint
    arrives in Phase 2; this helper lets callers commit to a stable
    API now and benefit from the faster path automatically once the
    agent route lights up.

    Returns whatever ``run_in_windows`` returns
    (``WindowsExecResult``); callers should treat the result as
    opaque and rely on its ``.ok`` / ``.rc`` / ``.stdout`` /
    ``.stderr`` attributes.
    """
    from winpodx.core.windows_exec import run_in_windows

    return run_in_windows(cfg, script, timeout=timeout, description=description)
