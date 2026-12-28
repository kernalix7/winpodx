"""GUI with a remote pod (``pod.ssh_host``): pod-host facts, no local fixes, remote tails."""

from __future__ import annotations

import os
import subprocess
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from winpodx.core.config import Config  # noqa: E402
from winpodx.core.pod import remote  # noqa: E402
from winpodx.setup_wizard.host_state import PreflightReport  # noqa: E402


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _facts(**overrides) -> remote.RemoteFacts:
    base = dict(
        home="/srv/pods",
        uid=1001,
        machine="x86_64",
        kernel="6.8.0",
        mem_total_kb=64 * 1024**2,
        cpu_count=16,
        load1=0.5,
        cpu_flags=frozenset({"vmx"}),
        cpu_vendor="intel",
        clocksource="tsc",
        virtualization=True,
        dev_kvm_present=True,
        dev_kvm_readable=True,
        nested_kvm=True,
        has_ss=True,
    )
    base.update(overrides)
    return remote.RemoteFacts(**base)


def _remote_cfg(**pod) -> Config:
    cfg = Config()
    cfg.pod.backend = "podman"
    cfg.pod.ssh_host = "pods@example.com"
    for key, value in pod.items():
        setattr(cfg.pod, key, value)
    cfg.pod.__post_init__()
    return cfg


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    remote.reset_cache()
    monkeypatch.setattr(remote, "_agent_has_identities", lambda: True)
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    yield
    remote.reset_cache()


# --- wizard model -----------------------------------------------------------------


def test_collect_answers_never_probes_this_machine_for_a_remote_pod(monkeypatch):
    from winpodx.gui._setup_wizard_model import collect_answers

    monkeypatch.setattr(remote, "facts", lambda _c: _facts())
    monkeypatch.setattr(
        "winpodx.utils.specs.detect_host_specs",
        lambda: pytest.fail("a remote pod must not be sized from this machine"),
    )
    cfg = _remote_cfg(cpu_cores=6, ram_gb=8)
    answers = collect_answers(cfg)
    assert (answers.cpu_cores, answers.ram_gb) == (6, 8)


def test_collect_answers_keeps_configured_sizes_when_pod_host_unreachable(monkeypatch):
    from winpodx.gui._setup_wizard_model import collect_answers

    monkeypatch.setattr(remote, "facts", lambda _c: None)
    cfg = _remote_cfg(cpu_cores=6, ram_gb=8)
    answers = collect_answers(cfg)
    assert (answers.cpu_cores, answers.ram_gb) == (6, 8)


def test_collect_answers_rewrites_a_leftover_local_storage_path_for_the_pod_host(monkeypatch):
    from winpodx.core.storage_migration import default_target_path
    from winpodx.gui._setup_wizard_model import collect_answers

    monkeypatch.setattr(remote, "facts", lambda _c: _facts())
    leftover = _remote_cfg(storage_path=str(default_target_path()))
    assert collect_answers(leftover).storage_path == "~/.local/share/winpodx/storage"
    explicit = _remote_cfg(storage_path="/srv/pods/windows")
    assert collect_answers(explicit).storage_path == "/srv/pods/windows"
    # A reinstall must never read an empty (named-volume) storage as a change.
    assert collect_answers(_remote_cfg()).storage_path == ""


def test_host_spec_summary_names_the_pod_host(monkeypatch):
    from winpodx.gui._setup_wizard_model import host_spec_summary

    monkeypatch.setattr(remote, "facts", lambda _c: _facts())
    assert host_spec_summary(_remote_cfg()).startswith("Pod host:")
    assert host_spec_summary(Config()).startswith("Host:")
    monkeypatch.setattr(remote, "facts", lambda _c: None)
    assert "pods@example.com" in host_spec_summary(_remote_cfg())


# --- prerequisites page -------------------------------------------------------------


def test_prerequisites_page_reads_the_pod_host_and_offers_no_local_fix(monkeypatch):
    from winpodx.gui._setup_wizard_prereq import PrerequisitesPage

    _qapp()
    cfg = _remote_cfg()
    monkeypatch.setattr(Config, "path", classmethod(lambda cls: MagicMock(exists=lambda: True)))
    monkeypatch.setattr(Config, "load", classmethod(lambda cls: cfg))
    monkeypatch.setattr(remote, "facts", lambda _c: _facts())
    monkeypatch.setattr(
        "winpodx.gui._setup_wizard_prereq.inspect_preflight", lambda *a, **k: PreflightReport(())
    )
    page = PrerequisitesPage()
    page.show()
    texts = " ".join(label.text() for label in page.findChildren(QLabel))
    assert "pods@example.com" in texts
    assert "not on this machine" in texts
    assert not page._fix_btn.isVisible()
    assert page.can_proceed()
    page.close()


# --- pod log tails run as the remote client ------------------------------------------


class _Permissive:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._cfg = cfg

    def __getattr__(self, name: str):
        value = MagicMock(name=name)
        object.__setattr__(self, name, value)
        return value


def _fake_popen(seen: list[dict]) -> MagicMock:
    def popen(cmd, **kwargs):
        seen.append({"cmd": list(cmd), "env": kwargs.get("env")})
        proc = MagicMock()
        proc.stdout = iter(())
        proc.stderr = iter(())
        proc.pid = 4242
        return proc

    return popen


def test_logs_page_tails_the_pod_host_container(monkeypatch):
    import winpodx.gui._main_window_logs  # noqa: F401 -- ensures the module is loaded
    from winpodx.gui._main_window_logs import LogsMixin

    class Host(_Permissive, LogsMixin):
        pass

    seen: list[dict] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen(seen))
    Host(_remote_cfg(container_name="winpodx-windows"))._on_follow_pod_log()
    raw_host = Host(_remote_cfg(container_name="winpodx-windows"))
    raw_host._tail_proc_raw = None  # the permissive harness would otherwise read as "running"
    raw_host._start_raw_pod_tail()
    tails = [s for s in seen if s["cmd"][:2] == ["podman", "logs"]]
    assert len(tails) == 2
    assert all(s["env"]["CONTAINER_HOST"] == "ssh://pods@example.com" for s in tails)


def test_local_pod_tails_inherit_the_environment(monkeypatch):
    import winpodx.gui._main_window_logs  # noqa: F401 -- ensures the module is loaded
    from winpodx.gui._main_window_logs import LogsMixin

    class Host(_Permissive, LogsMixin):
        pass

    cfg = Config()
    cfg.pod.backend = "podman"
    cfg.pod.container_name = "winpodx-windows"
    host = Host(cfg)
    seen: list[dict] = []
    monkeypatch.setattr(subprocess, "Popen", _fake_popen(seen))
    host._on_follow_pod_log()
    assert seen[0]["env"] is None  # host_env() outside an AppImage: inherit
