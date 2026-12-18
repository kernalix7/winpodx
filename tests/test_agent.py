# SPDX-License-Identifier: MIT
"""Tests for the host-side AgentClient (Phase 1: /health, Phase 2: /exec)."""

from __future__ import annotations

import base64
import errno
import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib import error as urllib_error

import pytest

from winpodx.core import agent
from winpodx.core.agent import (
    AGENT_PORT,
    AgentAuthError,
    AgentClient,
    AgentError,
    AgentRequestRejectedError,
    AgentTimeoutError,
    AgentUnavailableError,
    ExecResult,
)
from winpodx.core.config import Config


class _FakeResponse:
    """Minimal context-manager stand-in for urllib's HTTPResponse."""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *a: object) -> None:
        pass


@pytest.fixture
def cfg() -> Config:
    return Config()


@pytest.fixture
def client(cfg: Config) -> AgentClient:
    return AgentClient(cfg)


def _patch_urlopen(monkeypatch, fake):
    monkeypatch.setattr("winpodx.core.agent._OPENER.open", fake)


def test_client_ignores_proxy_and_refuses_redirects(monkeypatch, cfg):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/redirected")
            self.end_headers()

        do_POST = do_GET

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setattr(agent, "_OPENER", agent._build_opener())
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        client = AgentClient(cfg, base_url=f"http://127.0.0.1:{server.server_port}", token="test")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(AgentUnavailableError, match="/health returned HTTP 302"):
                client.health()
            with pytest.raises(AgentUnavailableError, match="/exec returned HTTP 302"):
                client.exec("Write-Output ok")
        finally:
            server.shutdown()
            thread.join()

    assert requests == ["/health", "/exec"]


class TestHealth:
    def test_happy_path_returns_parsed_json(self, monkeypatch, client):
        body = json.dumps({"ok": True, "version": "0.2.2"}).encode("utf-8")
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["timeout"] = timeout
            captured["headers"] = dict(req.header_items())
            return _FakeResponse(body, status=200)

        _patch_urlopen(monkeypatch, fake_urlopen)

        result = client.health()

        assert result == {"ok": True, "version": "0.2.2"}
        assert captured["url"] == "http://127.0.0.1:8765/health"
        assert captured["method"] == "GET"
        assert captured["timeout"] == 5.0
        # No Authorization header on /health.
        header_keys = {k.lower() for k in captured["headers"]}
        assert "authorization" not in header_keys

    def test_no_token_succeeds(self, monkeypatch, tmp_path, cfg):
        """/health must work even when ~/.config/winpodx/agent_token.txt is absent."""
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        client = AgentClient(cfg)
        body = b'{"ok": true}'

        def fake_urlopen(req, timeout=None):
            return _FakeResponse(body, status=200)

        _patch_urlopen(monkeypatch, fake_urlopen)

        result = client.health()
        assert result == {"ok": True}

    def test_connection_refused_raises_unavailable(self, monkeypatch, client):
        def fake_urlopen(req, timeout=None):
            raise urllib_error.URLError(ConnectionRefusedError("connection refused"))

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentUnavailableError, match="unreachable"):
            client.health()

    def test_500_raises_unavailable(self, monkeypatch, client):
        def fake_urlopen(req, timeout=None):
            raise urllib_error.HTTPError(
                req.full_url, 500, "Internal Server Error", hdrs=None, fp=io.BytesIO(b"")
            )

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentUnavailableError, match="500"):
            client.health()

    def test_503_raises_unavailable(self, monkeypatch, client):
        def fake_urlopen(req, timeout=None):
            raise urllib_error.HTTPError(
                req.full_url, 503, "Service Unavailable", hdrs=None, fp=io.BytesIO(b"")
            )

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentUnavailableError, match="503"):
            client.health()

    def test_timeout_raises_timeout(self, monkeypatch, client):
        def fake_urlopen(req, timeout=None):
            raise socket.timeout("timed out")

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentTimeoutError):
            client.health()

    def test_urlerror_socket_timeout_raises_timeout(self, monkeypatch, client):
        def fake_urlopen(req, timeout=None):
            raise urllib_error.URLError(socket.timeout("timed out"))

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentTimeoutError):
            client.health()

    def test_non_json_raises_unavailable(self, monkeypatch, client):
        def fake_urlopen(req, timeout=None):
            return _FakeResponse(b"<html>not json</html>", status=200)

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentUnavailableError, match="non-JSON"):
            client.health()

    def test_401_raises_auth_error(self, monkeypatch, client):
        """/health is unauthenticated, but if a misconfigured server returns
        401 anyway, surface it as AgentAuthError so callers can disambiguate."""

        def fake_urlopen(req, timeout=None):
            raise urllib_error.HTTPError(
                req.full_url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b"")
            )

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentAuthError):
            client.health()


class TestTokenLazyLoad:
    def test_token_missing_raises_unavailable(self, monkeypatch, tmp_path, cfg):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        client = AgentClient(cfg)

        with pytest.raises(AgentUnavailableError, match="missing"):
            client._token()

    def test_token_empty_raises_unavailable(self, monkeypatch, tmp_path, cfg):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        path = tmp_path / "winpodx" / "agent_token.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")

        client = AgentClient(cfg)

        with pytest.raises(AgentUnavailableError, match="empty"):
            client._token()

    def test_auth_ready_reports_missing_token(self, monkeypatch, tmp_path, cfg):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        client = AgentClient(cfg)

        ok, detail = client.auth_ready()

        assert ok is False
        assert "missing" in detail

    def test_auth_ready_ok_when_token_exists(self, monkeypatch, tmp_path, cfg):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        path = tmp_path / "winpodx" / "agent_token.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("deadbeef" * 8)
        client = AgentClient(cfg)

        ok, detail = client.auth_ready()

        assert ok is True
        assert detail == ""

    def test_token_loaded_and_cached(self, monkeypatch, tmp_path, cfg):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        path = tmp_path / "winpodx" / "agent_token.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("deadbeef" * 8)

        client = AgentClient(cfg)
        first = client._token()
        # Delete file — cache should still serve.
        path.unlink()
        second = client._token()

        assert first == second == "deadbeef" * 8


class TestExec:
    @pytest.fixture
    def authed_client(self, cfg: Config) -> AgentClient:
        """Client with a pre-cached token so _token() never touches disk."""
        return AgentClient(cfg, token="cafebabe" * 8)

    def test_exec_happy_path(self, monkeypatch, authed_client):
        body = json.dumps({"rc": 0, "stdout": "ok\n", "stderr": ""}).encode("utf-8")
        captured: dict = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["timeout"] = timeout
            captured["headers"] = dict(req.header_items())
            captured["body"] = req.data
            return _FakeResponse(body, status=200)

        _patch_urlopen(monkeypatch, fake_urlopen)

        result = authed_client.exec("Write-Output ok", timeout=15)

        assert isinstance(result, ExecResult)
        assert result.rc == 0
        assert result.stdout == "ok\n"
        assert result.stderr == ""
        assert result.ok is True
        assert captured["url"] == "http://127.0.0.1:8765/exec"
        assert captured["method"] == "POST"
        assert captured["timeout"] == 20.0  # timeout + five-second response grace
        # Authorization header present.
        header_keys = {k.lower(): v for k, v in captured["headers"].items()}
        assert header_keys["authorization"] == "Bearer " + "cafebabe" * 8
        # Body is JSON with base64-encoded script.
        sent = json.loads(captured["body"].decode("utf-8"))
        assert sent["timeout_sec"] == 15
        assert base64.b64decode(sent["script"]).decode("utf-8") == "Write-Output ok"

    def test_exec_deadline_allows_response_grace_at_minimum_timeout(
        self, monkeypatch, authed_client
    ):
        # Given: a successful guest response and the minimum valid timeout.
        body = json.dumps({"rc": 0, "stdout": "", "stderr": ""}).encode("utf-8")
        captured: dict = {}

        def fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            captured["body"] = req.data
            return _FakeResponse(body, status=200)

        _patch_urlopen(monkeypatch, fake_urlopen)

        # When: the client executes the script.
        authed_client.exec("Write-Output ok", timeout=1)

        # Then: the guest gets the requested timeout and the client keeps five seconds of grace.
        sent = json.loads(captured["body"].decode("utf-8"))
        assert sent["timeout_sec"] == 1
        assert captured["timeout"] == 6.0

    def test_exec_honors_shorter_response_deadline(self, monkeypatch, authed_client):
        def fake_urlopen(req, timeout=None):
            assert timeout == 0.25
            assert json.loads(req.data)["timeout_sec"] == 1
            raise socket.timeout("timed out")

        _patch_urlopen(monkeypatch, fake_urlopen)
        with pytest.raises(AgentTimeoutError):
            authed_client.exec("Write-Output ok", timeout=1, response_timeout=0.25)

    def test_exec_missing_token_never_dispatches(self, monkeypatch, cfg):
        _patch_urlopen(monkeypatch, lambda *_a, **_kw: pytest.fail("must not dispatch"))
        with pytest.raises(AgentRequestRejectedError, match="token file missing"):
            AgentClient(cfg).exec("Write-Output ok")

    def test_exec_token_rejected(self, monkeypatch, authed_client):
        def fake_urlopen(req, timeout=None):
            raise urllib_error.HTTPError(
                req.full_url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b"")
            )

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentAuthError, match="401"):
            authed_client.exec("Write-Output ok")

    def test_exec_timeout(self, monkeypatch, authed_client):
        def fake_urlopen(req, timeout=None):
            raise socket.timeout("timed out")

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentTimeoutError):
            authed_client.exec("Start-Sleep 90", timeout=5)

    @pytest.mark.parametrize("wrapped", [False, True])
    @pytest.mark.parametrize(
        "error",
        [
            ConnectionRefusedError("connection refused"),
            socket.gaierror(socket.EAI_NONAME, "name lookup failed"),
            OSError(errno.ENETUNREACH, "network unreachable"),
            OSError(errno.EHOSTUNREACH, "host unreachable"),
        ],
    )
    def test_exec_connection_rejection(self, monkeypatch, authed_client, error, wrapped):
        def fake_urlopen(req, timeout=None):
            if wrapped:
                raise urllib_error.URLError(error)
            raise error

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentRequestRejectedError, match="unreachable"):
            authed_client.exec("Write-Output ok")

    def test_exec_connection_reset_is_not_a_proven_rejection(self, monkeypatch, authed_client):
        def fake_urlopen(req, timeout=None):
            raise urllib_error.URLError(ConnectionResetError("response lost"))

        _patch_urlopen(monkeypatch, fake_urlopen)
        with pytest.raises(AgentUnavailableError) as exc:
            authed_client.exec("Write-Output ok")
        assert not isinstance(exc.value, AgentRequestRejectedError)

    def test_exec_500(self, monkeypatch, authed_client):
        def fake_urlopen(req, timeout=None):
            raise urllib_error.HTTPError(
                req.full_url, 500, "Internal Server Error", hdrs=None, fp=io.BytesIO(b"")
            )

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentUnavailableError, match="500"):
            authed_client.exec("Write-Output ok")

    def test_exec_non_json_response(self, monkeypatch, authed_client):
        def fake_urlopen(req, timeout=None):
            return _FakeResponse(b"<html>boom</html>", status=200)

        _patch_urlopen(monkeypatch, fake_urlopen)

        with pytest.raises(AgentError, match="non-JSON"):
            authed_client.exec("Write-Output ok")


class TestRunViaAgentOrFreerdp:
    def test_phase1_always_falls_back_to_run_in_windows(self, monkeypatch, cfg):
        """Phase 1 stub must route everything through run_in_windows."""
        from winpodx.core.windows_exec import WindowsExecResult

        captured = {}

        def fake_run_in_windows(cfg_inner, payload, **kwargs):
            captured["payload"] = payload
            captured["kwargs"] = kwargs
            return WindowsExecResult(rc=0, stdout="ok", stderr="")

        monkeypatch.setattr("winpodx.core.windows_exec.run_in_windows", fake_run_in_windows)

        from winpodx.core.agent import run_via_agent_or_freerdp

        result = run_via_agent_or_freerdp(cfg, "Write-Output ok", description="test", timeout=15)

        assert result.rc == 0
        assert captured["payload"] == "Write-Output ok"
        assert captured["kwargs"]["timeout"] == 15
        assert captured["kwargs"]["description"] == "test"


def test_agent_base_url_follows_rdp_ip_manual_backend():
    # #426: manual backend pointed at a VM not on loopback — the agent host
    # must follow cfg.rdp.ip, the same address RDP uses.
    cfg = Config()
    cfg.pod.backend = "manual"
    cfg.rdp.ip = "LTSC11P.local"
    client = AgentClient(cfg)
    assert client.base_url == f"http://LTSC11P.local:{AGENT_PORT}"


def test_agent_base_url_defaults_to_loopback():
    # podman/docker: cfg.rdp.ip defaults to 127.0.0.1 (port forwarded to host
    # loopback), so the agent host stays loopback — unchanged behaviour.
    client = AgentClient(Config())
    assert client.base_url == f"http://127.0.0.1:{AGENT_PORT}"


def test_agent_base_url_brackets_ipv6_literal():
    cfg = Config()
    cfg.rdp.ip = "fe80::1"
    client = AgentClient(cfg)
    assert client.base_url == f"http://[fe80::1]:{AGENT_PORT}"


def test_agent_explicit_base_url_overrides_cfg():
    cfg = Config()
    cfg.rdp.ip = "LTSC11P.local"
    client = AgentClient(cfg, base_url="http://10.0.0.5:9999")
    assert client.base_url == "http://10.0.0.5:9999"
