# Security Policy

**English** | [한국어](docs/SECURITY.ko.md)

## Supported Versions

| Version | Supported |
|---------|-----------|
| Latest  | Yes       |

## Reporting a Vulnerability

Please report security vulnerabilities through GitHub Security Advisories:

**[Report a vulnerability](https://github.com/kernalix7/winpodx/security/advisories/new)**

**Do NOT open a public issue for security vulnerabilities.**

### What to Include

- **Description**: A clear description of the vulnerability
- **Steps to Reproduce**: Detailed steps to reproduce the issue
- **Impact**: The potential impact of the vulnerability
- **Affected Components**: Which modules or files are affected
- **Environment**:
  - Operating System and version
  - Python version
  - FreeRDP version
  - Desktop Environment
  - Display Server (X11/Wayland)

## Response Timeline

| Step | Timeframe |
|------|-----------|
| Acknowledgment | Within 48 hours |
| Assessment | Within 7 days |
| Fix | Within 30 days |

## Scope

The following areas are considered in scope for security reports:

- **Command injection in subprocess calls**: Unsanitized input passed to shell commands
- **Credential exposure in config files**: Passwords or secrets stored in plaintext
- **RDP session hijacking**: Unauthorized access to active RDP sessions
- **Path traversal in UNC conversion**: Manipulation of Windows/Linux path translation
- **Privilege escalation via backend management**: Unauthorized privilege gain through container or VM backends

## Out of Scope

The following are considered out of scope:

- Attacks requiring physical access to the machine
- Social engineering attacks
- Vulnerabilities in third-party dependencies (report these to the upstream project)

## Security Best Practices

This project follows these security practices:

- **Input validation on subprocess arguments**: All arguments passed to subprocess calls are validated and sanitized
- **Askpass preferred over plaintext passwords**: Interactive password prompts (askpass) are used instead of storing passwords in plaintext
- **XDG-compliant file permissions**: Configuration files follow XDG Base Directory Specification with appropriate file permissions
- **No secrets in code or git**: Secrets, credentials, and API keys are never committed to the repository
- **RDP transport security**: Managed guests require TLS (SecurityLayer=2). Manual connections negotiate TLS or NLA without allowing legacy RDP security.
- **Windows build pinning**: Feature updates blocked via registry policy; security updates install normally
- **Container-isolated RDP**: RDP port is bound to 127.0.0.1 only; not exposed to the network

## Host <-> Guest Trust Model

WinPodX treats the Windows guest as a **semi-trusted** component, not a trusted
extension of the host. This section documents how that trust boundary is drawn
and enforced, specifically for the app-discovery channel introduced in v0.1.7.

### Provisioning scope and threat assumptions

WinPodX provisions the Windows guest itself inside a rootless Podman container
(or, optionally, Docker / libvirt). Because the host controls the image, the
unattended-install answer file, and the OEM post-install scripts, a freshly
provisioned guest starts in a known-good state.

WinPodX assumes a **single-user Linux host**. Other local accounts are not
considered isolated from WinPodX services: loopback bindings prevent direct
network access but do not prevent access by other host users.

However, JSON emitted by `scripts/windows/discover_apps.ps1` is treated as
**semi-trusted input**: it is not attacker-controlled network data, but it is
also not implicitly trusted code. The guest can be corrupted through entirely
legitimate Windows-side activity, for example:

- A malicious `.lnk` dropped into the user's Start Menu folder.
- A rogue `AppxManifest.xml` from a sideloaded UWP package.
- Supply-chain compromise of a Windows application the user installed
  themselves (installer trojan, auto-update hijack, etc.).

Any of these can cause the discovery script to emit hostile metadata. The host
side must therefore validate everything the guest sends before it is allowed to
influence the host filesystem or any executed command line.

### Host-side validation pipeline

The host enforces the trust boundary with a layered set of guards. Each of
these rejects malformed guest output before it can be written to disk or
interpolated into a subprocess argument list:

- **`_CONTAINER_NAME_RE`** — the container name pulled from the host config is
  scrubbed against an allowlist regex before it is passed as a subprocess arg.
- **`_AUMID_RE`** — the UWP launch URI must match
  `^[A-Za-z0-9._-]+![A-Za-z0-9._-]+$`, i.e. a bare
  `PackageFamilyName!AppId`. Anything else is refused.
- **`_WM_CLASS_RE`** — the WM class hint used for desktop-entry
  `StartupWMClass=` must be a safe Linux identifier.
- **Slug regex** — every slug derived from a guest-supplied app name is
  sanitized to `[a-z0-9_-]{1,64}` before it is used as a filesystem path
  component.
- **`_MAX_APPS` (500)** — a hard cap on the total number of discovered
  entries accepted per run.
- **`_MAX_ICON_BYTES` (1 MiB per icon)** — a per-icon size cap.
- **`_MAX_PATH_LEN`** — a cap on the length of guest-provided path strings.
- **Host-side stdout cap (64 MiB)** — the subprocess reader bounds the total
  bytes consumed from the guest, so a misbehaving guest cannot OOM the host.
- **PNG-only icons** — guest-discovered application and document icons must
  have the PNG signature and bounded dimensions before decoding. Validation
  uses Qt or a standard-library PNG chunk/CRC check. Guest SVGs are rejected.
- **`_safe_rmtree`** — refuses to delete any path outside
  `~/.local/share/winpodx/apps/`.
- **`_is_within`** — refuses to write any path outside the WinPodX user data
  directory.
- **List-args subprocess only** — all subprocess invocations pass an argv
  list; `shell=True` is never used on guest-derived strings.

Pillow is used for reverse-open conversion of host-side Linux application
icons, not for guest app discovery. Python 3.10 uses Pillow 12.3, the newest
compatible release, and does not receive the security fixes in Pillow 13.0.
Use Python 3.11 or newer to get those fixes.

### Secret flow direction

Secrets flow **host -> guest only**. The RDP password is generated on the host
by `core/compose.py` `generate_password`, written into the guest through
unattended-install compose environment variables, and rotated on a
host-controlled schedule.

The discovery JSON carries **no credentials** in either direction. The
`guest -> host` channel is strictly typed as `{app metadata, icon bytes}` and
nothing else, so a compromised guest cannot exfiltrate host secrets through
this channel because the channel has no field that could carry them.

### Guest-compromise impact

By default, FreeRDP's `+home-drive` gives the Windows guest **read-write
access to the entire host `$HOME`** while the RDP session is active. A compromised
guest can read or modify files that the host user can access through that
share. Set `pod.home_share` to a dedicated folder to narrow the share used by
RemoteApp and desktop launches. The separate FreeRDP guest-command fallback
still redirects the entire home directory.

The app-discovery channel has a separate, more limited attack surface:

**Possible:**

- Bogus `.desktop` entries appearing in the user's app menu (with names
  already sanitized through the slug regex).
- A PNG crafted specifically to exercise the `QImage` parser.
- Broken launches for malicious AUMIDs that fail `_AUMID_RE` validation (the
  launch simply never happens).

**What the discovery validation is designed to prevent:**

- Discovery asset writes outside the WinPodX data and hicolor icon directories.
- Command injection into FreeRDP, Podman, Docker, or virsh argument lists.
- Credential exfiltration (no credentials traverse the guest -> host
  direction).

Additionally, the Windows guest runs under **rootless Podman** by default, so
even a full guest-kernel RCE does not grant host root. A guest-compromise
attacker is confined to the unprivileged user namespace that hosts the guest
container.

## PCI/VFIO passthrough (opt-in)

PCI passthrough is disabled by default and requires an explicit device
assignment plus the CLI `--force` option or GUI confirmation. Enabling it is a
deliberate exception to the normal container-isolation posture:

- VFIO isolates hardware at the IOMMU-group level. Windows receives only the
  PCI functions selected for QEMU, but the container is given the group's
  `/dev/vfio/<group>` file descriptor. Every sibling device in that group must
  therefore be detached from its host driver and treated as part of the same
  trust boundary; a QEMU or container compromise can affect the whole group.
- A passed-through device can perform DMA into memory mapped for the guest.
  Containment depends on a correctly enabled host IOMMU (Intel VT-d or AMD-Vi),
  not solely on the rootless container user namespace.
- On SELinux hosts, raw USB or PCI device access requires `label=disable` for
  the Windows container. WinPodX emits that option only while a passthrough
  device path is exposed; disabling USB live access and removing all PCI
  assignments restores the normal container label.
- Rootless Podman does not bypass host device permissions. VFIO group nodes are
  commonly root-owned, so the operator must grant the user access with an ACL
  or udev rule before passthrough can work.

WinPodX fails closed while generating the pod configuration: every assigned
PCI device must resolve to an ASCII-numeric IOMMU group. Missing or malformed
groups are rejected before a `/dev/vfio/<group>` path or usable compose
configuration is produced.

## Attribution

We appreciate responsible disclosure and will credit reporters in release notes (unless anonymity is preferred).
