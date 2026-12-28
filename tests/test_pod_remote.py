"""Remote pod (``pod.ssh_host``): ssh plumbing, runtime env, facts, staging."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from winpodx.core.config import Config, _sanitise_ssh_host
from winpodx.core.pod import remote
from winpodx.core.pod.remote import RemoteError, SshTarget

FACTS_OUTPUT = """\
home=/srv/pods
uid=1001
machine=x86_64
kernel=6.8.0-arch1-1
mem_kb=32878592
cpu_count=8
load1=1.25
cpu_flags= fpu vmx svm_constant_tsc_constant nonstop_tsc constant_tsc
cpu_vendor=AuthenticAMD
clocksource=tsc
virt=vt-x
kvm=present
kvm_rw=yes
nested=yes
ss=yes
"""


def _cfg(host: str = "pods@example.com", backend: str = "podman") -> Config:
    cfg = Config()
    cfg.pod.backend = backend
    cfg.pod.ssh_host = host
    cfg.pod.__post_init__()
    return cfg


def _facts(**overrides) -> remote.RemoteFacts:
    base = dict(
        home="/srv/pods",
        uid=1001,
        machine="x86_64",
        kernel="6.8.0-arch1-1",
        mem_total_kb=32878592,
        cpu_count=8,
        load1=1.25,
        cpu_flags=frozenset({"fpu", "vmx", "constant_tsc", "nonstop_tsc"}),
        cpu_vendor="amd",
        clocksource="tsc",
        virtualization=True,
        dev_kvm_present=True,
        dev_kvm_readable=True,
        nested_kvm=True,
        has_ss=True,
    )
    base.update(overrides)
    return remote.RemoteFacts(**base)


class _FakeRun:
    """Stands in for ``subprocess.run`` inside :mod:`remote`."""

    def __init__(self, responses):
        # responses: list of (predicate(argv) -> bool, CompletedProcess)
        self.responses = responses
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        for matches, result in self.responses:
            if matches(list(argv)):
                return result
        return subprocess.CompletedProcess(argv, 255, "", "unexpected call")


def _ok(argv, stdout=""):
    return subprocess.CompletedProcess(argv, 0, stdout, "")


@pytest.fixture(autouse=True)
def _clean_caches(monkeypatch):
    remote.reset_cache()
    # Hermetic by default: a loaded agent means no default-key probe touches ssh.
    monkeypatch.setattr(remote, "_agent_has_identities", lambda: True)
    yield
    remote.reset_cache()


# --- config -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pods@example.com", "pods@example.com"),
        ("example.com", "example.com"),
        ("example.com:2222", "example.com:2222"),
        ("ssh://pods@example.com:2222/run/user/1000/podman/podman.sock", "pods@example.com:2222"),
        ("[fd00::1]", "[fd00::1]"),
        ("u@[fd00::1]:22", "u@[fd00::1]:22"),
        ("  pods@example.com  ", "pods@example.com"),
        ("", ""),
        (None, ""),
        ("bad host", ""),
        ("u@h;rm -rf /", ""),
        ("u@h:99999", ""),
        ("u@h:0", ""),
        ("u@h/path", "u@h"),
        ("https://example.com", ""),
    ],
)
def test_sanitise_ssh_host(raw, expected):
    assert _sanitise_ssh_host(raw) == expected


def test_ssh_host_round_trips_through_save_and_load(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = Config()
    cfg.pod.ssh_host = "ssh://pods@example.com/x"
    cfg.pod.ssh_identity = "~/keys/pod"
    cfg.pod.__post_init__()
    cfg.save()
    loaded = Config.load()
    assert loaded.pod.ssh_host == "pods@example.com"
    assert loaded.pod.ssh_identity == str(Path("~/keys/pod").expanduser())


# --- target + env -----------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "target"),
    [
        ("example.com", SshTarget("", "example.com", 22)),
        ("pods@example.com", SshTarget("pods", "example.com", 22)),
        ("example.com:2222", SshTarget("", "example.com", 2222)),
        ("pods@[fd00::1]:2222", SshTarget("pods", "[fd00::1]", 2222)),
    ],
)
def test_ssh_target_parses_user_host_port(host, target):
    assert remote.ssh_target(_cfg(host)) == target


def test_container_uri_omits_default_port():
    assert SshTarget("pods", "example.com", 22).container_uri == "ssh://pods@example.com"
    assert SshTarget("", "example.com", 2222).container_uri == "ssh://example.com:2222"


def test_local_pod_has_no_remote_vars_and_inherits_env(monkeypatch):
    cfg = Config()
    cfg.pod.ssh_host = ""
    cfg.pod.__post_init__()
    assert remote.is_remote(cfg) is False
    assert remote.remote_runtime_vars(cfg) == {}
    assert remote.runtime_env(cfg) is None


def test_remote_podman_gets_container_host_and_key(monkeypatch):
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: "/home/u/.ssh/id_rsa")
    cfg = _cfg("pods@example.com:2222")
    assert remote.remote_runtime_vars(cfg) == {
        "CONTAINER_HOST": "ssh://pods@example.com:2222",
        "CONTAINER_SSHKEY": "/home/u/.ssh/id_rsa",
    }
    env = remote.runtime_env(cfg)
    assert env is not None
    assert env["CONTAINER_HOST"] == "ssh://pods@example.com:2222"
    assert env["PATH"] == os.environ.get("PATH")  # the rest of the environment is kept


def test_remote_podman_without_identity_only_sets_container_host(monkeypatch):
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    assert remote.remote_runtime_vars(_cfg()) == {"CONTAINER_HOST": "ssh://pods@example.com"}


def test_remote_docker_uses_docker_host(monkeypatch):
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: "/k")
    assert remote.remote_runtime_vars(_cfg(backend="docker")) == {
        "DOCKER_HOST": "ssh://pods@example.com"
    }


def test_ssh_base_args_and_command(monkeypatch):
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: "/keys/pod")
    cfg = _cfg("pods@example.com:2222")
    assert remote.ssh_base_args(cfg) == [
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-p",
        "2222",
        "-i",
        "/keys/pod",
    ]
    assert remote.ssh_command(cfg, "podman", "ps") == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-p",
        "2222",
        "-i",
        "/keys/pod",
        "pods@example.com",
        "--",
        "podman",
        "ps",
    ]


# --- identity ---------------------------------------------------------------


def test_ssh_identity_explicit_wins(monkeypatch):
    monkeypatch.setattr(remote, "_agent_has_identities", lambda: True)
    cfg = _cfg()
    cfg.pod.ssh_identity = "/keys/explicit"
    assert remote.ssh_identity(cfg) == "/keys/explicit"


def test_ssh_identity_defers_to_a_loaded_agent(monkeypatch):
    monkeypatch.setattr(remote, "_agent_has_identities", lambda: True)
    assert remote.ssh_identity(_cfg()) is None


def test_ssh_identity_probes_default_keys_when_agent_is_empty(monkeypatch):
    monkeypatch.setattr(remote, "_agent_has_identities", lambda: False)
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(parents=True)
    (ssh_dir / "id_ed25519").write_text("not the one")
    (ssh_dir / "id_rsa").write_text("the one")

    probed: list[str] = []

    def fake(argv, **kwargs):
        assert argv[0] == "ssh" and argv[-1] == "true"
        probed.append(argv[argv.index("-i") + 1])
        accepted = str(ssh_dir / "id_rsa")
        return (
            _ok(argv)
            if argv[argv.index("-i") + 1] == accepted
            else subprocess.CompletedProcess(argv, 255, "", "Permission denied")
        )

    monkeypatch.setattr(remote.subprocess, "run", fake)
    cfg = _cfg()
    assert remote.ssh_identity(cfg) == str(ssh_dir / "id_rsa")
    assert probed == [str(ssh_dir / "id_ed25519"), str(ssh_dir / "id_rsa")]
    # cached per host: a second ask doesn't probe again
    assert remote.ssh_identity(cfg) == str(ssh_dir / "id_rsa")
    assert len(probed) == 2


def test_ssh_identity_none_when_nothing_is_accepted(monkeypatch):
    monkeypatch.setattr(remote, "_agent_has_identities", lambda: False)
    monkeypatch.setattr(
        remote.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 255, "", "")
    )
    assert remote.ssh_identity(_cfg()) is None


# --- facts ------------------------------------------------------------------


def test_parse_facts_derives_vendor_virtualization_and_nested():
    parsed = remote._parse_facts(FACTS_OUTPUT)
    assert parsed is not None
    assert parsed.home == "/srv/pods"
    assert parsed.uid == 1001
    assert parsed.kernel == "6.8.0-arch1-1"
    assert round(parsed.mem_total_gb, 2) == 31.36
    assert parsed.cpu_vendor == "amd"
    assert parsed.virtualization is True
    assert parsed.dev_kvm_present and parsed.dev_kvm_readable
    assert parsed.nested_kvm is True
    assert parsed.has_ss and parsed.clocksource_is_tsc
    assert parsed.clocksource_is_tsc is True


def test_parse_facts_handles_arm_and_unknown_nested():
    parsed = remote._parse_facts("home=/h\nmachine=aarch64\nkvm=present\ncpu_flags=\n")
    assert parsed is not None
    assert parsed.virtualization is True  # aarch64: /dev/kvm is the signal
    assert parsed.cpu_vendor == "arm"
    assert parsed.nested_kvm is None
    assert parsed.mem_total_gb == 0.0


def test_parse_facts_requires_home():
    assert remote._parse_facts("uid=0\n") is None


def test_facts_runs_one_ssh_probe_and_caches_success(monkeypatch):
    fake = _FakeRun([(lambda a: a[0] == "ssh", _ok([], FACTS_OUTPUT))])
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    monkeypatch.setattr(remote.subprocess, "run", fake)
    cfg = _cfg()
    assert remote.facts(cfg) == remote.facts(cfg)
    assert len(fake.calls) == 1
    assert fake.calls[0][-2:] == ["sh", "-s"]


def test_facts_failure_is_not_cached(monkeypatch):
    fake = _FakeRun([(lambda a: True, subprocess.CompletedProcess([], 255, "", "denied"))])
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    monkeypatch.setattr(remote.subprocess, "run", fake)
    cfg = _cfg()
    assert remote.facts(cfg) is None
    assert remote.facts(cfg) is None
    assert len(fake.calls) == 2


def test_tuning_host_facts_shapes_the_probe_for_specs(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: _facts(nested_kvm=False))
    host = remote.tuning_host_facts(_cfg())
    assert host is not None
    assert host.cpu_vendor == "amd"
    assert host.clocksource_is_tsc
    assert host.nested_kvm is False
    assert host.cpu_count == 8


# --- paths + probes on the pod host -----------------------------------------


def test_server_path_is_local_home_for_a_local_pod():
    cfg = Config()
    cfg.pod.ssh_host = ""
    cfg.pod.__post_init__()
    assert remote.server_path(cfg, "~/x") == str(Path.home() / "x")
    assert remote.server_path(cfg, "/abs/x") == "/abs/x"


def test_server_path_uses_pod_host_home(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: _facts(home="/srv/pods"))
    assert remote.server_path(_cfg(), "~/.local/share/winpodx/storage") == (
        "/srv/pods/.local/share/winpodx/storage"
    )
    assert remote.server_path(_cfg(), "/data/win") == "/data/win"
    assert remote.remote_oem_dir(_cfg()) == "/srv/pods/.config/winpodx/oem"


def test_server_path_raises_when_pod_host_unreachable(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: None)
    with pytest.raises(RemoteError, match="cannot reach pod host"):
        remote.server_path(_cfg(), "~/x")
    assert remote.server_path(_cfg(), "/abs") == "/abs"  # absolute paths need no probe


def test_storage_free_gb_parses_df(monkeypatch):
    seen: dict[str, object] = {}

    def fake(argv, **kwargs):
        seen["stdin"] = kwargs.get("input")
        return _ok(argv, "385242060\n")

    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    monkeypatch.setattr(remote.subprocess, "run", fake)
    assert 367 < remote.storage_free_gb(_cfg(), "/srv/pods/storage") < 368
    assert "df -Pk" in seen["stdin"]  # the script travels on stdin, never inline


def test_storage_free_gb_none_on_failure(monkeypatch):
    fake = _FakeRun([(lambda a: True, subprocess.CompletedProcess([], 1, "", "no df"))])
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    monkeypatch.setattr(remote.subprocess, "run", fake)
    assert remote.storage_free_gb(_cfg(), "/x") is None


def test_occupied_ports_reports_bound_tcp_ports(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: _facts())
    seen: dict[str, object] = {}

    def fake(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["stdin"] = kwargs.get("input")
        return _ok(argv, "3390\n4445\n")

    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    monkeypatch.setattr(remote.subprocess, "run", fake)
    assert remote.occupied_ports(_cfg(), [3390, 8007, 8765, 4445]) == [3390, 4445]
    # ports are passed as arguments to `sh -s` (no remote-shell word splitting)
    tail = seen["argv"]
    assert tail[-7:-5] == ["sh", "-s"] and tail[-5] == "winpodx-ports"
    assert tail[-4:] == ["3390", "8007", "8765", "4445"]
    assert "ss -H -tln" in seen["stdin"]


def test_occupied_ports_empty_without_ss_or_host(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: _facts(has_ss=False))
    assert remote.occupied_ports(_cfg(), [3390]) == []
    monkeypatch.setattr(remote, "facts", lambda _cfg: None)
    assert remote.occupied_ports(_cfg(), [3390]) == []


# --- OEM staging ------------------------------------------------------------


def test_stage_oem_makes_the_dir_then_rsyncs(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: _facts())
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    ssh_calls: list[list[str]] = []
    rsync_calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        if argv[0] == "ssh":
            ssh_calls.append(list(argv))
            return _ok(argv)
        assert argv[0] == "rsync"
        rsync_calls.append(list(argv))
        return _ok(argv)

    monkeypatch.setattr(remote.subprocess, "run", fake_run)
    remote.stage_oem(_cfg(), Path("/local/oem"))
    assert ssh_calls == [
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "pods@example.com",
            "--",
            "mkdir",
            "-p",
            "--",
            "/srv/pods/.config/winpodx/oem",
        ]
    ]
    assert len(rsync_calls) == 1
    rsync = rsync_calls[0]
    assert rsync[:4] == ["rsync", "-a", "-s", "-e"]
    assert "ssh -o BatchMode=yes -o ConnectTimeout=10" == rsync[4]
    assert rsync[5:] == ["/local/oem/", "pods@example.com:/srv/pods/.config/winpodx/oem/"]


def test_stage_oem_raises_when_mkdir_fails(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: _facts())
    monkeypatch.setattr(remote, "ssh_identity", lambda _cfg: None)
    monkeypatch.setattr(
        remote.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "read-only filesystem"),
    )
    with pytest.raises(RemoteError, match="read-only filesystem"):
        remote.stage_oem(_cfg(), Path("/local/oem"))


def test_stage_payload_is_a_no_op_locally(monkeypatch):
    monkeypatch.setattr(remote, "stage_oem", lambda *_a, **_k: pytest.fail("must not stage"))
    remote.stage_payload(Config())


# --- diagnosing podman's ssh client -----------------------------------------


def test_explain_known_hosts_points_at_the_offending_line(tmp_path):
    known = tmp_path / "known_hosts"
    known.write_text("h1 ssh-ed25519 AAAA\n10.0.0.5 ssh-mldsa44-ed25519 AAAA\n")
    text = (
        f"Error: unable to connect to Podman socket: knownhosts: {known}:2: "
        "ssh: unknown key algorithm: ssh-mldsa44-ed25519"
    )
    hint = remote.explain_runtime_failure(text)
    assert hint is not None
    assert "ssh-keygen -R 10.0.0.5" in hint
    assert "UpdateHostKeys no" in hint


def test_explain_known_hosts_without_a_readable_line():
    hint = remote.explain_runtime_failure("knownhosts: /nope:9: ssh: unknown key algorithm: x")
    assert hint is not None and "ssh-keygen -R <host>" in hint


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("ssh: handshake failed: EOF", "pod.ssh_identity"),
        ("Unable to authenticate", "ssh-add"),
        ("--group-add keep-groups option is not supported in remote mode", "remote connection"),
        ("Host key verification failed.", "ssh <pod host>"),
        ("Permission denied (publickey).", "ssh <pod host>"),
    ],
)
def test_explain_other_failures(text, needle):
    hint = remote.explain_runtime_failure(text)
    assert hint is not None and needle in hint


def test_explain_returns_none_for_unrelated_text():
    assert remote.explain_runtime_failure("podman ps: database locked") is None
    assert remote.explain_runtime_failure("") is None


# --- compose for a remote pod -------------------------------------------------


def _compose(cfg: Config) -> str:
    from winpodx.core.pod.compose import _build_compose_content

    return _build_compose_content(cfg)


def test_remote_compose_drops_keep_groups_keeps_annotation_and_uses_pod_host_paths(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(remote, "facts", lambda _cfg: _facts(cpu_flags=frozenset({"fpu", "vmx"})))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    cfg = _cfg()
    cfg.pod.storage_path = "~/.local/share/winpodx/storage"
    cfg.pod.usb_live = True
    text = _compose(cfg)
    assert "group_add" not in text
    assert 'run.oci.keep_original_groups: "1"' in text
    assert "- /srv/pods/.config/winpodx/oem:/oem:Z" in text
    assert "- /srv/pods/.local/share/winpodx/storage:/storage:Z" in text
    assert "/dev/bus/usb" not in text
    assert "DISK_ROTATION" not in text  # can't stat a pod-host path from here
    # Tuned from the pod host's cpuinfo, not this machine's: the probe reported
    # no constant_tsc, so invtsc must be explicitly off whatever this host has.
    assert "-invtsc" in text


def test_remote_compose_tuning_fails_loudly_when_pod_host_unreachable(monkeypatch):
    monkeypatch.setattr(remote, "facts", lambda _cfg: None)
    with pytest.raises(RemoteError, match="cannot reach pod host"):
        _compose(_cfg())


def test_local_compose_keeps_keep_groups(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    cfg = Config()
    cfg.pod.backend = "podman"
    cfg.pod.__post_init__()
    assert "group_add" in _compose(cfg)


# --- wiring: lifecycle, status, preflight, ports, refusals --------------------

pytestmark = pytest.mark.usefixtures("sufficient_host_ram")


def test_start_pod_closes_a_stale_tunnel_before_preflight_and_ensures_one_after_start(
    monkeypatch,
):
    from unittest.mock import MagicMock

    import winpodx.core.pod.lifecycle as lifecycle
    from winpodx.core.pod.backend import PodState

    cfg = _cfg()
    monkeypatch.setattr(remote, "facts", lambda _c: _facts())  # RAM preflight reads the pod host
    backend = MagicMock()
    backend.is_running.return_value = False
    backend.wait_for_ready.return_value = True
    events: list[object] = []
    monkeypatch.setattr(lifecycle, "get_backend", lambda _c: backend)
    monkeypatch.setattr(lifecycle, "check_host_ports", lambda _c: events.append("preflight") or [])
    monkeypatch.setattr("winpodx.core.pod.disguise.validate_disguise_image", lambda _c: None)
    monkeypatch.setattr(lifecycle.tunnel, "stop_tunnel", lambda c: events.append("stop_tunnel"))
    monkeypatch.setattr(
        lifecycle.tunnel,
        "ensure_tunnel",
        lambda c, running=None: events.append(("ensure", running)) or True,
    )
    assert start_pod_via(lifecycle, cfg) is PodState.RUNNING
    assert events == ["stop_tunnel", "preflight", ("ensure", True)]


def start_pod_via(lifecycle, cfg):
    return lifecycle.start_pod(cfg).state


def test_stop_pod_closes_the_tunnel(monkeypatch):
    from unittest.mock import MagicMock

    import winpodx.core.pod.lifecycle as lifecycle
    from winpodx.core.pod.backend import PodState

    cfg = _cfg()
    backend = MagicMock()
    monkeypatch.setattr(lifecycle, "get_backend", lambda _c: backend)
    closed: list[int] = []
    monkeypatch.setattr(lifecycle.tunnel, "stop_tunnel", lambda c: closed.append(1))
    assert lifecycle.stop_pod(cfg).state is PodState.STOPPED
    assert closed == [1]


def test_pod_status_ensures_the_tunnel_while_running_and_closes_it_when_stopped(monkeypatch):
    from unittest.mock import MagicMock

    import winpodx.core.pod.backend as pod_backend
    from winpodx.core.pod.backend import PodState

    cfg = _cfg()
    backend = MagicMock()
    backend.is_running.return_value = True
    backend.is_paused.return_value = False
    monkeypatch.setattr(pod_backend, "get_backend", lambda _c: backend)
    monkeypatch.setattr(pod_backend, "check_rdp_port", lambda ip, port, **k: True)
    seen: list[bool] = []
    monkeypatch.setattr(
        pod_backend.tunnel, "ensure_tunnel", lambda c, running=None: seen.append(running) or True
    )
    assert pod_backend.pod_status(cfg).state is PodState.RUNNING
    backend.is_running.return_value = False
    assert pod_backend.pod_status(cfg).state is PodState.STOPPED
    assert seen == [True, False]


def test_check_host_ports_reports_pod_host_conflicts(monkeypatch):
    from winpodx.core.pod.ports import check_host_ports, format_port_conflict_error

    cfg = _cfg()
    monkeypatch.setattr("winpodx.core.pod.ports._port_in_use", lambda *a, **k: False)
    probes: list[list[int]] = []
    monkeypatch.setattr(
        remote, "occupied_ports", lambda c, ports: probes.append(list(ports)) or [3390]
    )
    conflicts = check_host_ports(cfg)
    assert [c.port for c in conflicts] == [3390]
    assert conflicts[0].bind == "pod host pods@example.com"
    assert "pod host pods@example.com:3390" in format_port_conflict_error(conflicts)
    assert sorted(probes[0]) == [3390, 4445, 8007, 8765]
    monkeypatch.setattr(remote, "is_remote", lambda c: False)
    assert check_host_ports(cfg) == []


def _remote_preflight(cfg, monkeypatch, *, reachable=True, iso_path=None):
    from winpodx.setup_wizard import host_state
    from winpodx.utils.deps import DepCheck

    monkeypatch.setattr(remote, "facts", lambda _c: _facts() if reachable else None)
    monkeypatch.setattr(remote, "storage_free_gb", lambda c, p: 300.0)
    monkeypatch.setattr("winpodx.utils.deps.check_compose_provider", lambda backend: True)
    monkeypatch.setattr("winpodx.utils.deps.shutil.which", lambda c: f"/usr/bin/{c}")
    seen: dict[str, object] = {}

    def fake_daemon(cmd, *, timeout=8.0, env=None):
        seen["env"] = env
        return (True, "")

    monkeypatch.setattr("winpodx.utils.deps.check_backend_daemon", fake_daemon)
    monkeypatch.setattr("winpodx.backend.podman.is_rootless_podman", lambda cfg=None: True)
    deps = {
        "freerdp": DepCheck("freerdp", True),
        "podman": DepCheck("podman", True, daemon_reachable=None),
    }
    return host_state.inspect_preflight(cfg, deps=deps, iso_path=iso_path), seen


def test_preflight_reads_the_pod_host_and_hands_the_remote_env_to_the_daemon_probe(
    monkeypatch,
):
    cfg = _cfg()
    cfg.pod.storage_path = "~/.local/share/winpodx/storage"
    report, seen = _remote_preflight(cfg, monkeypatch)
    assert report.ready, report.message()
    env = seen["env"]
    assert env is not None and env["CONTAINER_HOST"] == "ssh://pods@example.com"
    # a remote pod reports the pod host's RAM, not this machine's
    monkeypatch.setattr("winpodx.utils.specs.detect_host_ram_gib", lambda: 4.0)
    assert host_state_ram(cfg) == pytest.approx(31.36, rel=0.01)


def host_state_ram(cfg):
    from winpodx.setup_wizard import host_state

    return host_state._host_ram_gib_for(cfg)


def test_preflight_fails_with_an_ssh_issue_when_pod_host_unreachable(monkeypatch):
    report, _ = _remote_preflight(_cfg(), monkeypatch, reachable=False)
    assert not report.ready
    assert [issue.key for issue in report.failures] == ["ssh"]


def test_preflight_refuses_a_local_iso_for_a_remote_pod(monkeypatch, tmp_path):
    iso = tmp_path / "win11.iso"
    iso.write_bytes(b"x")
    report, _ = _remote_preflight(_cfg(), monkeypatch, iso_path=str(iso))
    assert not report.ready
    assert "iso" in [issue.key for issue in report.failures]


def test_grow_disk_and_autogrow_decline_a_remote_pod():
    from winpodx.core.disk import DiskError, grow_disk, maybe_autogrow

    cfg = _cfg()
    cfg.pod.disk_autogrow = True
    assert maybe_autogrow(cfg) is False
    with pytest.raises(DiskError, match="remote pod"):
        grow_disk(cfg)


def test_storage_migration_declines_a_remote_pod():
    from unittest.mock import MagicMock

    from winpodx.core.storage_migration import execute_migration, plan_migration

    cfg = _cfg()
    plan = plan_migration(cfg)
    assert isinstance(plan, str) and "remote pod" in plan
    result = execute_migration(cfg, MagicMock())
    assert result.status == "failed" and "remote pod" in result.detail


def test_usbredir_attach_declines_a_remote_pod():
    from winpodx.core.devices import DeviceConfig
    from winpodx.core.usbredir import HmpError, attach

    cfg = _cfg()
    with pytest.raises(HmpError, match="remote pod"):
        attach("podman", "winpodx-windows", DeviceConfig("usb", "1234:5678", "Dongle"), cfg=cfg)


def test_device_cli_attach_declines_a_remote_pod(monkeypatch, capsys):
    import argparse

    from winpodx.cli import device as device_cli

    monkeypatch.setattr(device_cli.Config, "load", classmethod(lambda cls: _cfg()))
    ns = argparse.Namespace(
        device_command="attach", id="1234:5678", type=None, label=None, force=False
    )
    with pytest.raises(SystemExit) as exc:
        device_cli._attach(ns)
    assert exc.value.code == 1
    assert "remote pod" in capsys.readouterr().err


# --- `pod recreate --wipe-storage` on a remote pod ------------------------------


def test_wipe_named_volume_runs_through_the_remote_client(monkeypatch, capsys):
    import subprocess

    from winpodx.cli import pod as cli_pod

    cfg = _cfg()
    cfg.pod.storage_path = ""
    monkeypatch.setattr(remote, "ssh_identity", lambda _c: None)
    seen: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cli_pod._wipe_pod_storage(cfg)
    assert seen["argv"] == ["podman", "volume", "rm", "-f", "winpodx-data"]
    assert seen["env"]["CONTAINER_HOST"] == "ssh://pods@example.com"
    assert "Removed volume" in capsys.readouterr().out


def test_wipe_bind_mount_runs_on_the_pod_host(monkeypatch, capsys):
    import subprocess

    from winpodx.cli import pod as cli_pod

    cfg = _cfg()
    cfg.pod.storage_path = "~/.local/share/winpodx/storage"
    monkeypatch.setattr(remote, "facts", lambda _c: _facts())
    monkeypatch.setattr(remote, "ssh_identity", lambda _c: None)
    seen: dict[str, object] = {}

    def fake_ssh(cfg_, *argv, stdin=None, timeout=None):
        seen["argv"] = list(argv)
        seen["stdin"] = stdin
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(remote, "run_ssh", fake_ssh)
    cli_pod._wipe_pod_storage(cfg, keep_iso=True)
    assert seen["argv"] == ["sh", "-s"]
    assert "d=/srv/pods/.local/share/winpodx/storage" in seen["stdin"]
    assert "! -name '*.iso'" in seen["stdin"]
    out = capsys.readouterr().out
    assert "on pod host pods@example.com" in out

    monkeypatch.setattr(
        remote, "run_ssh", lambda *a, **k: subprocess.CompletedProcess([], 0, "absent\n", "")
    )
    cli_pod._wipe_pod_storage(cfg)
    assert "absent; nothing to wipe" in capsys.readouterr().out

    monkeypatch.setattr(
        remote,
        "run_ssh",
        lambda *a, **k: subprocess.CompletedProcess([], 1, "", "Permission denied"),
    )
    cli_pod._wipe_pod_storage(cfg)
    assert "Permission denied" in capsys.readouterr().out


def test_remote_disguise_mirrors_the_pod_host_identity(monkeypatch, tmp_path):
    monkeypatch.setattr(
        remote,
        "facts",
        lambda _c: _facts(
            cpu_vendor_id="AuthenticAMD", cpu_model="Ryzen 9 9950X", dmi={"sys_vendor": "PodMaker"}
        ),
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    text = _compose(_cfg())
    assert "manufacturer=PodMaker" in text  # the pod host's DMI, not this machine's
    assert "manufacturer=AuthenticAMD" in text
    assert "version=Ryzen-9-9950X" in text  # _smbios_safe collapses the space


def test_parse_facts_collects_dmi_and_cpu_identity():
    parsed = remote._parse_facts(
        "home=/h\ndmi_sys_vendor=PodMaker\ndmi_product_name=Box 1\n"
        "cpu_vendor_id=AuthenticAMD\ncpu_model=Ryzen 9\n"
    )
    assert parsed.dmi == {"sys_vendor": "PodMaker", "product_name": "Box 1"}
    assert parsed.cpu_vendor_id == "AuthenticAMD" and parsed.cpu_model == "Ryzen 9"


# --- storage_path validation for a pod-host path ---------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/srv/pods/windows", "/srv/pods/windows"),
        ("/var/lib/winpodx/x", "/var/lib/winpodx/x"),
        ("~/x", "~/x"),
        ("/etc/winpodx", ""),
        ("/var/winpodx", ""),
        ("/usr", ""),
        ("/srv/'x", ""),
        ("relative/x", ""),
    ],
)
def test_sanitise_storage_path_pod_host_paths(path, expected):
    from winpodx.core.config import _sanitise_storage_path

    assert _sanitise_storage_path(path, remote_pod=True) == expected
    # locally, anything outside the home allowlist is still refused
    assert _sanitise_storage_path("/srv/pods/windows") == ""


def test_ssh_host_decides_whose_path_storage_is(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = Config()
    cfg.pod.ssh_host = "u@h"
    cfg.pod.storage_path = "/srv/pods/windows"
    cfg.pod.__post_init__()
    assert cfg.pod.storage_path == "/srv/pods/windows"
    cfg.pod.ssh_host = ""
    cfg.pod.__post_init__()
    assert cfg.pod.storage_path == ""
