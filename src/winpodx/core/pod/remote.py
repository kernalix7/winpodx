# SPDX-License-Identifier: MIT
"""Remote pod: the Windows container runs on a server reached over ssh.

``pod.ssh_host`` names a server with podman; nothing else about the pod
changes shape -- same container name, same loopback ports, same OEM payload,
just there instead of here. Two pieces make that transparent to the rest of
winpodx:

* **Control plane.** Every ``podman`` / ``podman-compose`` call runs with
  :func:`runtime_env`, which adds ``CONTAINER_HOST=ssh://<host>`` (plus
  ``CONTAINER_SSHKEY`` when an identity is known) so the local podman CLI is
  a remote client of the server's podman. podman dials with its own Go ssh
  client, which honours neither ``~/.ssh/config`` nor ControlMaster -- hence
  the explicit identity fallback in :func:`ssh_identity` and the diagnosis
  of its ``known_hosts`` parser in :func:`explain_runtime_failure`.

* **Data plane.** RDP, the guest agent, SMB and VNC are published on the
  *server's* loopback. :mod:`winpodx.core.pod.tunnel` forwards them onto
  this host's loopback so the hard-coded ``127.0.0.1`` addresses everywhere
  else stay true, and the plain-HTTP agent never touches a network.

The OEM payload is generated locally (bundle copy, agent token, SMBIOS blob)
and read by the container there, so :func:`stage_payload` rsyncs it before
any container (re)start and compose renders the OEM / storage bind mounts as
server-side paths (:func:`server_path`). Host facts for compose tuning and
preflight come from the server through one ssh probe (:func:`facts`).
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from winpodx.backend._hostenv import host_env
from winpodx.core.config import Config
from winpodx.utils.specs import HostSpecs, TuningHostFacts

log = logging.getLogger(__name__)

_SSH_CONNECT_TIMEOUT = 10
_DEFAULT_IDENTITIES = ("id_ed25519", "id_ecdsa", "id_rsa")


class RemoteError(RuntimeError):
    """A remote-pod operation could not be carried out over ssh."""


def is_remote(cfg: Config) -> bool:
    """True when the pod's container runs on the server named by ``pod.ssh_host``."""
    return bool(getattr(cfg.pod, "ssh_host", "") or "")


@dataclass(frozen=True)
class SshTarget:
    """Parsed ``pod.ssh_host``: optional user, host, optional port."""

    user: str
    host: str
    port: int = 22

    @property
    def destination(self) -> str:
        """What ``ssh`` / ``rsync`` take on the command line."""
        return f"{self.user}@{self.host}" if self.user else self.host

    @property
    def container_uri(self) -> str:
        """``CONTAINER_HOST`` / ``DOCKER_HOST`` value for this target."""
        base = f"ssh://{self.destination}"
        return f"{base}:{self.port}" if self.port != 22 else base


def ssh_target(cfg: Config) -> SshTarget | None:
    """Parse the sanitised ``pod.ssh_host`` (``[user@]host[:port]``), or None."""
    text = (getattr(cfg.pod, "ssh_host", "") or "").strip()
    if not text:
        return None
    if "@" in text:
        user, rest = text.rsplit("@", 1)
    else:
        user, rest = "", text
    if rest.startswith("["):
        host, _, tail = rest.partition("]")
        host += "]"
        port = int(tail[1:]) if tail.startswith(":") else 22
    else:
        host, _, port_text = rest.partition(":")
        port = int(port_text) if port_text else 22
    return SshTarget(user=user, host=host, port=port)


# ---------------------------------------------------------------------------
# ssh plumbing shared by podman-remote (via env), the tunnel and rsync
# ---------------------------------------------------------------------------


_agent_has_keys: bool | None = None
_probed_identity: dict[str, str | None] = {}


def _agent_has_identities() -> bool:
    """True when ``SSH_AUTH_SOCK`` names an agent that holds at least one key."""
    global _agent_has_keys
    if _agent_has_keys is None:
        _agent_has_keys = False
        if os.environ.get("SSH_AUTH_SOCK"):
            try:
                proc = subprocess.run(
                    ["ssh-add", "-L"], capture_output=True, text=True, timeout=5, check=False
                )
                _agent_has_keys = proc.returncode == 0
            except (OSError, subprocess.SubprocessError):
                _agent_has_keys = False
    return _agent_has_keys


def _probe_identity(target: SshTarget) -> str | None:
    """First default key file the pod host accepts, found by trying each once.

    OpenSSH would do this itself, but podman's client takes a single
    ``CONTAINER_SSHKEY`` -- and "the first ``~/.ssh/id_*`` that exists" is
    not the same as "the one the host lets you in with".
    """
    key = f"{target.destination}:{target.port}"
    if key in _probed_identity:
        return _probed_identity[key]
    found: str | None = None
    for name in _DEFAULT_IDENTITIES:
        candidate = Path.home() / ".ssh" / name
        if not candidate.is_file():
            continue
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=5",
            "-i",
            str(candidate),
        ]
        if target.port != 22:
            cmd += ["-p", str(target.port)]
        cmd += [target.destination, "--", "true"]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=15, check=False, env=host_env()
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            found = str(candidate)
            break
    _probed_identity[key] = found
    return found


def ssh_identity(cfg: Config) -> str | None:
    """Private key to hand to ssh, or None to let ssh / the agent decide.

    ``pod.ssh_identity`` wins when set. Otherwise a key is only forced when
    the agent has nothing to offer -- podman's Go client authenticates with
    the agent alone unless ``CONTAINER_SSHKEY`` names a file -- and then it
    is the default key the pod host actually accepts (:func:`_probe_identity`).
    """
    explicit = (getattr(cfg.pod, "ssh_identity", "") or "").strip()
    if explicit:
        return str(Path(explicit).expanduser())
    if _agent_has_identities():
        return None
    target = ssh_target(cfg)
    if target is None:
        return None
    return _probe_identity(target)


def ssh_base_args(cfg: Config) -> list[str]:
    """``ssh`` options for the pod host: non-interactive, bounded, keyed."""
    target = ssh_target(cfg)
    if target is None:
        return []
    args = ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={_SSH_CONNECT_TIMEOUT}"]
    if target.port != 22:
        args += ["-p", str(target.port)]
    identity = ssh_identity(cfg)
    if identity:
        args += ["-i", identity]
    return args


def ssh_command(cfg: Config, *remote_argv: str) -> list[str]:
    """Full ``ssh <host> -- <argv>`` command line for the pod host."""
    target = ssh_target(cfg)
    if target is None:
        raise RemoteError("pod.ssh_host is not set")
    return ["ssh", *ssh_base_args(cfg), target.destination, "--", *remote_argv]


def run_ssh(
    cfg: Config, *remote_argv: str, stdin: str | None = None, timeout: float = 30
) -> subprocess.CompletedProcess[str]:
    """Run one command on the pod host; never raises on a non-zero exit."""
    return subprocess.run(
        ssh_command(cfg, *remote_argv),
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=host_env(),
    )


def remote_rsync_command(cfg: Config, source: str, dest: str) -> list[str]:
    """``rsync`` from a local path to a path on the pod host, over the same ssh options."""
    target = ssh_target(cfg)
    if target is None:
        raise RemoteError("pod.ssh_host is not set")
    ssh_spec = shlex.join(["ssh", *ssh_base_args(cfg)])
    return ["rsync", "-a", "-s", "-e", ssh_spec, source, f"{target.destination}:{dest}"]


# ---------------------------------------------------------------------------
# Control plane: the environment podman / podman-compose run in
# ---------------------------------------------------------------------------


def remote_runtime_vars(cfg: Config) -> dict[str, str]:
    """Env vars that turn the local container CLI into a client of the pod host."""
    target = ssh_target(cfg)
    if target is None:
        return {}
    if cfg.pod.backend == "docker":
        # docker's CLI dials with OpenSSH, so the URI is all it needs.
        return {"DOCKER_HOST": target.container_uri}
    var = {"CONTAINER_HOST": target.container_uri}
    identity = ssh_identity(cfg)
    if identity:
        var["CONTAINER_SSHKEY"] = identity
    return var


def runtime_env(cfg: Config) -> dict[str, str] | None:
    """Environment for every container-runtime subprocess.

    ``host_env()`` (AppImage library-path hygiene) plus, for a remote pod,
    the vars from :func:`remote_runtime_vars`. Returns ``None`` for a local
    pod outside an AppImage so callers keep the inherit-the-environment
    semantics they had before remote pods existed. The remote vars are only
    ever injected here -- never exported globally -- so the user's own
    ``podman`` keeps talking to the local runtime.
    """
    extra = remote_runtime_vars(cfg)
    if not extra:
        return host_env()
    base = host_env()
    env = dict(base) if base is not None else dict(os.environ)
    env.update(extra)
    return env


# ---------------------------------------------------------------------------
# Host facts, read from the pod host
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RemoteFacts:
    """One-shot snapshot of the pod host, gathered over a single ssh call."""

    home: str
    uid: int
    machine: str
    kernel: str
    mem_total_kb: int
    cpu_count: int
    load1: float
    cpu_flags: frozenset[str]
    cpu_vendor: str
    clocksource: str
    virtualization: bool
    dev_kvm_present: bool
    dev_kvm_readable: bool
    nested_kvm: bool | None
    has_ss: bool
    # Identity the bare-metal disguise mirrors into the guest (SMBIOS): the
    # pod host's DMI strings and CPU, never this machine's.
    cpu_vendor_id: str = ""
    cpu_model: str = ""
    dmi: dict[str, str] = field(default_factory=dict)

    @property
    def clocksource_is_tsc(self) -> bool:
        return self.clocksource == "tsc"

    @property
    def mem_total_gb(self) -> float:
        return self.mem_total_kb / 1024**2


_FACTS_SCRIPT = """\
printf 'home=%s\\n' "$HOME"
printf 'uid=%s\\n' "$(id -u)"
printf 'machine=%s\\n' "$(uname -m 2>/dev/null)"
printf 'kernel=%s\\n' "$(uname -r 2>/dev/null)"
printf 'mem_kb=%s\\n' "$(awk '/^MemTotal:/{print $2}' /proc/meminfo 2>/dev/null)"
printf 'cpu_count=%s\\n' "$(getconf _NPROCESSORS_ONLN 2>/dev/null || nproc 2>/dev/null)"
printf 'load1=%s\\n' "$(cut -d' ' -f1 /proc/loadavg 2>/dev/null)"
printf 'cpu_flags=%s\\n' "$(grep -m1 '^flags' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | tr -s ' ')"
cpu_vendor="$(grep -m1 '^vendor_id' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | tr -d ' ')"
printf 'cpu_vendor=%s\\n' "$cpu_vendor"
clock="$(cat /sys/devices/system/clocksource/clocksource0/current_clocksource 2>/dev/null)"
printf 'clocksource=%s\\n' "$clock"
virt="$(lscpu 2>/dev/null | awk -F: '/^Virtualization:/{gsub(/[ \\t]/,"",$2);print $2}')"
printf 'virt=%s\\n' "$virt"
for f in sys_vendor product_name board_vendor board_name bios_vendor bios_version \
         bios_date chassis_vendor; do
  v="$(cat "/sys/class/dmi/id/$f" 2>/dev/null)"
  [ -n "$v" ] && printf 'dmi_%s=%s\\n' "$f" "$v"
done
vid="$(grep -m1 '^vendor_id' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | tr -d ' \\t')"
printf 'cpu_vendor_id=%s\\n' "$vid"
cmodel="$(grep -m1 '^model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | sed 's/^[ \\t]*//')"
printf 'cpu_model=%s\\n' "$cmodel"
if [ -e /dev/kvm ]; then printf 'kvm=present\\n'; else printf 'kvm=missing\\n'; fi
if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then printf 'kvm_rw=yes\\n'; else printf 'kvm_rw=no\\n'; fi
for m in kvm_intel kvm_amd; do
  f="/sys/module/$m/parameters/nested"
  if [ -r "$f" ]; then
    case "$(cat "$f")" in Y|1) printf 'nested=yes\\n';; N|0) printf 'nested=no\\n';; esac
  fi
done
if command -v ss >/dev/null 2>&1; then printf 'ss=yes\\n'; else printf 'ss=no\\n'; fi
"""

_FACTS: dict[str, RemoteFacts] = {}


def reset_cache() -> None:
    """Forget the pod-host facts, the key probe and the agent probe (tests)."""
    global _agent_has_keys
    _FACTS.clear()
    _probed_identity.clear()
    _agent_has_keys = None


def _normalise_cpu_vendor(raw: str, machine: str) -> str:
    v = (raw or "").strip().lower()
    if "intel" in v:
        return "intel"
    if "amd" in v:
        return "amd"
    if machine in ("aarch64", "arm64") and not v:
        return "arm"
    return v or "unknown"


def _parse_facts(output: str) -> RemoteFacts | None:
    fields: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    if "home" not in fields:
        return None
    flags = frozenset(fields.get("cpu_flags", "").split())
    machine = fields.get("machine", "")
    kvm_present = fields.get("kvm") == "present"
    virtualization = (
        "vmx" in flags
        or "svm" in flags
        or bool(fields.get("virt"))
        or (machine in ("aarch64", "arm64") and kvm_present)
    )
    nested = {"yes": True, "no": False}.get(fields.get("nested"))
    dmi = {key[len("dmi_") :]: value for key, value in fields.items() if key.startswith("dmi_")}
    try:
        mem_kb = int(fields.get("mem_kb", "0"))
        cpu_count = int(fields.get("cpu_count", "0"))
        load1 = float(fields.get("load1", "0") or 0)
        uid = int(fields.get("uid", "0"))
    except ValueError:
        return None
    return RemoteFacts(
        home=fields["home"],
        uid=uid,
        machine=machine,
        kernel=fields.get("kernel", ""),
        mem_total_kb=mem_kb,
        cpu_count=cpu_count,
        load1=load1,
        cpu_flags=flags,
        cpu_vendor=_normalise_cpu_vendor(fields.get("cpu_vendor", ""), machine),
        clocksource=fields.get("clocksource", ""),
        virtualization=virtualization,
        dev_kvm_present=kvm_present,
        dev_kvm_readable=fields.get("kvm_rw") == "yes",
        nested_kvm=nested,
        has_ss=fields.get("ss") == "yes",
        cpu_vendor_id=fields.get("cpu_vendor_id", ""),
        cpu_model=fields.get("cpu_model", ""),
        dmi=dmi,
    )


def facts(cfg: Config) -> RemoteFacts | None:
    """Snapshot of the pod host, or None when it cannot be reached over ssh.

    Successes are cached per host for the life of the process; failures are
    not, so a pod host that comes up mid-run is picked up on the next call.
    """
    target = ssh_target(cfg)
    if target is None:
        return None
    key = f"{target.destination}:{target.port}"
    cached = _FACTS.get(key)
    if cached is not None:
        return cached
    try:
        proc = run_ssh(cfg, "sh", "-s", stdin=_FACTS_SCRIPT, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("ssh probe of pod host %s failed to run: %s", target.destination, e)
        return None
    parsed = _parse_facts(proc.stdout) if proc.returncode == 0 else None
    if parsed is None:
        log.warning(
            "ssh probe of pod host %s failed (rc=%s): %s",
            target.destination,
            proc.returncode,
            proc.stderr.strip() or "no output",
        )
        hint = explain_runtime_failure(proc.stderr)
        if hint:
            log.warning("%s", hint)
        return None
    _FACTS[key] = parsed
    return parsed


def host_specs(cfg: Config) -> HostSpecs | None:
    """``HostSpecs`` of the pod host, so setup sizes the VM for the machine that runs it."""
    snapshot = facts(cfg)
    if snapshot is None:
        return None
    return HostSpecs(cpu_threads=snapshot.cpu_count, ram_gb=int(snapshot.mem_total_gb))


def server_home(cfg: Config) -> str | None:
    """``$HOME`` on the pod host, or None when it can't be reached."""
    snapshot = facts(cfg)
    return snapshot.home if snapshot is not None else None


def tuning_host_facts(cfg: Config) -> TuningHostFacts | None:
    """Pod-host facts in the shape ``detect_tuning_capability`` takes, or None."""
    snapshot = facts(cfg)
    if snapshot is None:
        return None
    return TuningHostFacts(
        cpu_flags=snapshot.cpu_flags,
        clocksource_is_tsc=snapshot.clocksource_is_tsc,
        kernel_release=snapshot.kernel,
        cpu_vendor=snapshot.cpu_vendor,
        mem_total_gb=snapshot.mem_total_gb,
        cpu_count=snapshot.cpu_count or 1,
        load1=snapshot.load1,
        nested_kvm=bool(snapshot.nested_kvm),
    )


def server_path(cfg: Config, raw: str) -> str:
    """Resolve ``raw`` (``~`` allowed) on the machine the container runs on.

    For a local pod this is ``Path.expanduser``; for a remote pod ``~`` means
    the pod host's home, so the compose bind mount lands where podman there
    will create it. Absolute paths are taken as server paths verbatim.
    """
    if raw in ("~",) or raw.startswith("~/"):
        if not is_remote(cfg):
            return str(Path(raw).expanduser())
        home = server_home(cfg)
        if home is None:
            target = ssh_target(cfg)
            raise RemoteError(
                f"cannot reach pod host {target.destination if target else '?'} over ssh "
                "to resolve its home directory"
            )
        return home + raw[1:]
    return raw


def storage_free_gb(cfg: Config, path: str) -> float | None:
    """Free space (GiB) on the pod host filesystem holding ``path`` (a server path)."""
    script = (
        f"p={shlex.quote(path)}\n"
        '[ -e "$p" ] || p="$HOME"\n'
        "df -Pk \"$p\" 2>/dev/null | awk 'NR==2{print $4}'\n"
    )
    try:
        proc = run_ssh(cfg, "sh", "-s", stdin=script, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("df on pod host failed to run: %s", e)
        return None
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip().splitlines()[0]) / 1024**2
    except (ValueError, IndexError):
        return None


def occupied_ports(cfg: Config, ports: list[int] | tuple[int, ...]) -> list[int]:
    """Loopback TCP ports on the pod host already bound by something else.

    Uses ``ss`` on the host; an unreachable host or a missing ``ss`` yields
    ``[]`` so the caller treats the check as unavailable rather than failed.
    """
    snapshot = facts(cfg)
    if snapshot is None or not snapshot.has_ss:
        return []
    script = (
        'for p in "$@"; do if ss -H -tln "sport = :$p" 2>/dev/null | grep -q .; '
        'then echo "$p"; fi; done\n'
    )
    # The script travels on stdin: ssh joins argv with spaces and the remote
    # login shell re-parses it, so an inline ``sh -c`` body would be split.
    try:
        proc = run_ssh(
            cfg,
            "sh",
            "-s",
            "winpodx-ports",
            *[str(p) for p in ports],
            stdin=script,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("port probe on pod host failed to run: %s", e)
        return []
    if proc.returncode != 0:
        return []
    found: list[int] = []
    for line in proc.stdout.split():
        if line.isdigit():
            found.append(int(line))
    return found


# ---------------------------------------------------------------------------
# OEM payload staging
# ---------------------------------------------------------------------------


def remote_oem_dir(cfg: Config) -> str:
    """Server-side path the compose file bind-mounts as ``/oem``."""
    return server_path(cfg, "~/.config/winpodx/oem")


def stage_oem(cfg: Config, oem_dir: Path) -> None:
    """Mirror the local OEM payload (``oem_dir``) to the pod host's OEM dir."""
    target = ssh_target(cfg)
    if target is None:
        return
    dest = remote_oem_dir(cfg)
    mkdir = run_ssh(cfg, "mkdir", "-p", "--", dest, timeout=20)
    if mkdir.returncode != 0:
        raise RemoteError(
            f"could not create {dest} on {target.destination}: {mkdir.stderr.strip()}"
        )
    cmd = remote_rsync_command(cfg, f"{oem_dir}/", f"{dest}/")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=900, check=False, env=host_env()
        )
    except FileNotFoundError as e:
        raise RemoteError("rsync is required to stage the OEM payload on a remote pod") from e
    except subprocess.SubprocessError as e:
        raise RemoteError(f"rsync to {target.destination} failed: {e}") from e
    if proc.returncode != 0:
        raise RemoteError(f"rsync to {target.destination}:{dest} failed: {proc.stderr.strip()}")
    log.info("Staged OEM payload to %s:%s", target.destination, dest)


def stage_payload(cfg: Config) -> None:
    """Bring the pod host's ``/oem`` in sync with what compose was generated against.

    Called before every container (re)start: the token is staged at setup,
    the SMBIOS blob at compose generation, refreshed bundle files on upgrade
    -- all locally, and the container reads the remote copy.
    """
    if not is_remote(cfg):
        return
    from winpodx.core.pod.compose import _find_oem_dir

    stage_oem(cfg, Path(_find_oem_dir()))


# ---------------------------------------------------------------------------
# Diagnosing podman's Go ssh client
# ---------------------------------------------------------------------------

_KNOWN_HOSTS_LINE_RE = re.compile(r"knownhosts:\s*(?P<path>[^:\s]+):(?P<line>\d+):")


def explain_runtime_failure(text: str) -> str | None:
    """Turn podman's remote-mode ssh errors into something actionable, or None."""
    low = (text or "").lower()
    if "unknown key algorithm" in low:
        m = _KNOWN_HOSTS_LINE_RE.search(text)
        where = ""
        remove = "<host>"
        if m:
            path, line_no = m.group("path"), int(m.group("line"))
            where = f" ({path} line {line_no})"
            try:
                fields = Path(path).read_text(encoding="utf-8").splitlines()[line_no - 1].split()
                if fields:
                    remove = fields[0]
            except (OSError, IndexError):
                pass
        return (
            f"podman's built-in ssh client cannot parse its known_hosts file{where}: a line "
            "uses a host-key algorithm it does not know (typically ssh-mldsa44-ed25519, "
            f"written by OpenSSH 10). Remove it with `ssh-keygen -R {remove}` and stop OpenSSH "
            "from re-adding it (`UpdateHostKeys no` for that host in ~/.ssh/config)."
        )
    if "handshake failed" in low or "unable to authenticate" in low:
        return (
            "podman could not authenticate to the pod host: its ssh client uses agent keys "
            "only unless CONTAINER_SSHKEY is set. Add your key to the agent (`ssh-add`) or "
            "run `winpodx config set pod.ssh_identity <key file>`."
        )
    if "not supported in remote mode" in low:
        return "that podman operation is not available through a remote connection."
    if "host key verification failed" in low or "permission denied" in low:
        return (
            "ssh to the pod host failed. Connect once by hand (`ssh <pod host>`) so its key "
            "is known and key-based login works without a prompt."
        )
    return None
