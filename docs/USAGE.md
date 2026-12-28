# Usage

**English** | [한국어](USAGE.ko.md)

CLI, GUI, configuration, and health checks. Everything you need after install.

## Launch an app

```bash
winpodx app run word              # Launch Word
winpodx app run word ~/doc.docx   # Open a file
winpodx app run desktop           # Full Windows desktop
```

Or just click an app icon in your application menu — WinPodX registers every discovered Windows app as a `.desktop` entry the first time the pod boots.

On desktops that show launcher actions, right-click a Windows app's launcher or grouped taskbar icon and choose **Windows Desktop** to open the full Windows desktop. This is a shortcut, not a copy of the Windows app's Jump List or a replacement for the Linux window menu. Run `winpodx app install-all` to update existing launchers.

### Reopening the full desktop

Reopening **Full Desktop** from the CLI, tray, or GUI reuses the tracked FreeRDP client. WinPodX invokes optional `wmctrl` or `xdotool` to request activation of that client's PID-owned X11/XWayland window, not another window with a similar title or class. These tools are not installed automatically and are not required to launch the desktop.

If the tools cannot request activation, WinPodX logs a warning and displays *The desktop session is already running, but its window could not be activated. Switch to the existing FreeRDP window.* The running session stays tracked and no duplicate client is started. A compositor, especially on Wayland, may also ignore an otherwise successful activation request; switch to the existing window manually in that case.

### Start or taskbar search keeps loading

First check whether the same Windows account has another session open. Run `quser` in a Windows Command Prompt; disconnected sessions are included. Save your work and **sign out** of the web viewer's Windows session and any RDP sessions for that account, including the Full Desktop session where search failed. Just closing the windows leaves the sessions signed in. Then open a fresh Full Desktop session and test search again. If you need to keep multiple sessions open, use **Start → All apps** or **Win+R** to start apps without search.

[Microsoft documents a Windows Search limitation](https://jpwinsup.github.io/blog/2026/12/08/Shell/Search/SearchNotWorkingInMultipleRDPSessionsWithSameUser/) on some multi-session builds: an earlier session can hold shared search data open, causing a later session for the same account to keep loading. This can also happen between a console session (the web viewer) and an RDP session, even while `WSearch` is running. If the problem persists with only one session, include your Windows build (`winver`), whether search works in the web viewer, and the `quser` session states (with usernames redacted) in a bug report.

## Using an existing Windows PC (manual RDP backend)

Use the `manual` backend to open the full desktop of an existing Windows PC without creating or managing a local VM. Install FreeRDP 3+ on Linux. On Windows Pro, Enterprise, Education, or Server, enable **Settings → System → Remote Desktop** and allow the account to connect. Windows Home cannot host RDP. Keep Network Level Authentication (NLA) enabled and allow the RDP port only on a trusted LAN or VPN.

Add or update these keys in `${XDG_CONFIG_HOME:-$HOME/.config}/winpodx/winpodx.toml`. Substitute the PC's address, your Windows account password (not a PIN), and an existing, dedicated Linux share directory. Use `rdp.domain` if needed. Keep the config file private (`chmod 600`) if it contains credentials.

```toml
[pod]
backend = "manual"
home_share = "/home/you/winpodx-share"

[rdp]
ip = "192.168.1.50"
port = 3389  # Standard Windows RDP port, not the local VM default 3390.
user = "Alice"
password = "your-windows-password"
media_drive_enabled = false
```

Run `winpodx app run desktop`. The manual backend lets FreeRDP negotiate the PC's RDP security policy; there is no need to disable NLA. The example limits home-drive sharing and disables the removable-media share. Without `home_share`, WinPodX shares your entire Linux home directory by default; clipboard redirection is also enabled.

WinPodX does not provision or control the PC. Enabling Remote Desktop alone does not set up individual RemoteApp windows, WinPodX app discovery, or reverse-open. On Windows client editions, an RDP connection can lock the local console.

### Provisioning limits

There is no supported `winpodx guest setup` command for an existing PC or VM. `winpodx provision`, `winpodx guest sync`, and `winpodx guest recover-oem` are not manual-backend installers. Do not run the bundled `config/oem/install.bat` on an existing machine: it is designed for the managed VM's first logon, changes machine-wide settings, and can restart Windows.

For now, use the RDP desktop path above. WinPodX does not install the guest agent, register reverse-open or file associations, add Defender exclusions, or configure RemoteApp or multi-session support on that machine. Do not expose the managed VM's plain-HTTP agent port on a LAN or the internet as a workaround. For these integrations, use a WinPodX-managed Windows VM; support for provisioning an existing guest is tracked in [#431](https://github.com/kernalix7/winpodx/issues/431).

## Running the pod on another machine (remote pod)

Set `pod.ssh_host` to a server you can reach over ssh and the Windows container runs there instead of on this machine. Everything else stays here: RemoteApp windows, desktop entries, `\\tsclient\home` sharing, clipboard, audio, the tray, the GUI. The server needs nothing beyond podman and sshd.

```toml
[pod]
backend = "podman"
ssh_host = "gdorn@algorthas.local"     # "[user@]host[:port]"; a pasted ssh://… URL is accepted too
# ssh_identity = "~/.ssh/id_ed25519"   # optional, see "Keys" below
```

Then run `winpodx setup` as usual (or `winpodx pod start`, then `winpodx provision`). `winpodx doctor` reports each piece separately: the pod host's `/dev/kvm`, ssh reachability, whether podman reaches the pod host, and the tunnel.

### What each side needs

| | This machine | Pod host |
|---|---|---|
| Packages | ssh, podman, podman-compose, FreeRDP 3 | sshd, podman |
| Access | key-based ssh login that works without a prompt (`ssh <host>`) | your public key in `~/.ssh/authorized_keys`; KVM (`/dev/kvm`); rootless podman with subuid/subgid entries |
| Disk | nothing | room for the Windows disk (64 GB by default) and the ISO download |

### How it works

- **Control plane.** Every `podman` / `podman-compose` call runs with `CONTAINER_HOST=ssh://<host>`, so this machine's podman acts as a remote client of the pod host's. The variable is injected into those calls only; your own `podman` keeps talking to the local runtime.
- **Data plane.** RDP (3390), the guest agent (8765), SMB (4445) and VNC (8007) are published on the pod host's loopback only. WinPodX keeps an `ssh -N -L` tunnel alive that maps them onto this machine's loopback while the container runs, and closes it when the container stops, so `pod start`'s local port check never trips over its own tunnel. `~/.ssh/config` applies to that connection (ControlMaster, ProxyJump, …).
- **Payload.** The OEM payload (agent, rdprrap, token, SMBIOS blob) is generated here and read by the container there, so it is rsynced to `~/.config/winpodx/oem` on the pod host before every container (re)start, including after a winpodx upgrade.
- **Host facts.** Compose is tuned from the pod host's CPU, kernel and RAM (one ssh probe); bind mounts are rendered as pod-host paths (`~` is the pod host's home, an absolute `pod.storage_path` is a pod-host path); `setup`'s preflight reads RAM, `/dev/kvm`, virtualization and free space there; and the port preflight checks both machines. `pod.usb_live` is ignored (the USB bus on the pod host is not the one your devices are on).
- **Keys.** podman's built-in ssh client honours neither `~/.ssh/config` nor anything beyond the keys already in `ssh-agent`: with an empty agent it needs `CONTAINER_SSHKEY`, so WinPodX uses `pod.ssh_identity` when set, otherwise the first default key in `~/.ssh` that the pod host accepts. OpenSSH 10 writes post-quantum host-key lines (`ssh-mldsa44-ed25519`) that podman's client cannot parse; if podman fails with `unknown key algorithm`, doctor names the offending `known_hosts` line and the fix: `ssh-keygen -R <host>` and `UpdateHostKeys no` for that host in `~/.ssh/config`.

### Not supported for a remote pod

USB/PCI passthrough and live USB (`device attach`), `setup --migrate-storage`, `install grow-disk` and disk auto-grow (both sized against this machine's free space), and staging a local Windows ISO with `--win-iso` (dockur downloads it on the pod host instead). Each refuses with a message rather than acting on the wrong machine. The GUI follows the same config: its pod-log tails, dashboard and Info page talk to the pod host, the setup wizard sizes and checks the pod host (and offers no local fix for it), and the Devices page explains why passthrough is unavailable. The wizard has no field for `pod.ssh_host` itself — set it with `winpodx config set pod.ssh_host …` first.

## CLI reference

```bash
# Apps
winpodx app list                  # List available apps
winpodx app run word              # Launch Word (auto-provisions on first run)
winpodx app run word ~/doc.docx   # Open a file in Word
winpodx app run desktop           # Full Windows desktop session
winpodx app install-all           # Register all apps in desktop menu
winpodx app sessions              # Show active sessions
winpodx app kill word             # Stop Word by slug (or use an ID from app sessions)
winpodx app refresh               # Re-scan the guest and rebuild the app list

# Pod lifecycle (container state only — see `guest` for in-guest ops, `install` for disk / install)
winpodx pod start --wait          # Start and wait for RDP readiness
winpodx pod stop                  # Stop (warns about active sessions)
winpodx pod status                # Status with session count
winpodx pod restart
winpodx pod recreate              # Regenerate compose + recreate container (Windows disk preserved)
winpodx pod wait-ready --logs     # Wait for Windows first-boot with progress + container logs (auto-extends on slow ISO download)

# Guest-side operations (renamed from `pod <x>` in 0.6.0 — old spellings still work with a deprecation notice)
winpodx guest apply-fixes         # Re-apply Windows-side runtime fixes (idempotent)
winpodx guest sync                # Push host updates (agent / urlacl / rdprrap / fixes) into the guest — no reinstall
winpodx guest sync --force        # Re-sync even when the guest version stamp already matches
winpodx guest sync-password       # Recover from password drift (cfg ↔ Windows)
winpodx guest multi-session on    # Toggle bundled rdprrap multi-session RDP
winpodx guest multi-session status
winpodx guest recover-oem         # Print noVNC PowerShell steps to download + run install.bat manually when dockur's first-boot OEM copy failed (#287)

# Install / disk operations (renamed from `pod install-* / pod grow-disk / pod disk-usage` in 0.6.0)
winpodx install status            # Reserved install-progress command (implementation pending)
winpodx install resume            # Reserved install-resume command (implementation pending)
winpodx install disk-usage        # Show Windows C: size / free / used% + auto-grow status (#318)
winpodx install grow-disk         # Add the auto-grow increment (default 32G) to the disk + extend C: (#318)
winpodx install grow-disk 128G    # Grow to an absolute size
winpodx install grow-disk --extend-only   # Just extend C: into existing unallocated space
winpodx install compact-disk      # Ask Windows to discard unused C: blocks without resizing

# Power management
winpodx power --suspend           # Pause container (free CPU, keep memory)
winpodx power --resume            # Resume paused container

# Host device passthrough (USB / PCI → Windows guest, #286)
winpodx device list               # List host USB / PCI devices + their attach state
winpodx device attach <id>        # Attach a host device (USB redirects live; PCI is boot-added)
winpodx device detach <id>        # Detach a device from the guest
winpodx device attach <id> --force   # Skip the guest-restart safety confirmation for a PCI device

# Security
winpodx rotate-password           # Rotate Windows RDP password (host config + Windows-side guest account)

# Reverse-open (host listener / guest sync)
winpodx host-open status          # Show listener daemon + manifest state
winpodx host-open list            # List discovered host apps (live or --cached)
winpodx host-open refresh         # Rescan host + push manifest to guest
winpodx host-open enable          # Turn reverse-open on
winpodx host-open disable         # Turn reverse-open off
winpodx host-open add <slug>      # Add app to allowlist
winpodx host-open remove <slug>   # Remove from allowlist (or --deny)
winpodx host-open start-listener
winpodx host-open stop-listener
winpodx host-open daemon-status

# Maintenance
winpodx cleanup                   # Remove Office lock files (~$*.*)
winpodx timesync                  # Force Windows time synchronization
winpodx debloat                   # Disable telemetry, ads, bloat
winpodx uninstall                 # Remove winpodx files (keeps container)
winpodx uninstall --purge         # Remove everything including config

# System
winpodx setup                     # Full setup: config + container + wait-ready + discovery + reverse-open
winpodx setup --customize         # Wizard: backend / VM settings / storage directory / optional local Windows ISO
winpodx setup-host                # Host prep wizard (kvm group, /etc/subuid, kvm module) via one pkexec prompt — AppImage users
winpodx provision                 # Post-pod-running chain (wait-ready → apply-fixes → discovery → reverse-open) — the single source of truth used by install.sh, setup, migrate, and the GUI bring-up (0.6.0 item B)
winpodx provision --retries N     # Override discovery retry count (default 5)
winpodx provision --require-agent # Hard-gate on the in-guest agent (used by fresh installs, #271)
winpodx migrate                   # Upgrade an existing guest in place (refresh agent.ps1 + scripts, re-apply fixes, re-discover, refresh reverse-open)
winpodx doctor                    # Read-only health diagnostic with per-check fix hints (deps / compose provider / pod / host ports / RDP / agent / disk / config / install state)
winpodx doctor --json             # Same checks, machine-readable JSON array of findings
winpodx doctor --quick            # Skip slow probes (container-health, guest exec) — cheap local checks only (< 1 s)
winpodx doctor --fix              # Idempotent auto-remediation for warn/fail findings that carry a fixer (dead agent, stale locks, missing desktop entries, OEM-version drift)
winpodx autostart on|off|status   # Start the Windows pod on login (opt-in; off by default)
winpodx language                  # Show the current UI language
winpodx language ko               # Set UI language: auto | en | ko | zh | ja | de | fr | it (auto = host locale)
# `winpodx info` and `winpodx check` are deprecated aliases of `winpodx doctor` — they still work, printing a one-line deprecation notice on stderr.
winpodx gui                       # Launch Qt6 main window (Dashboard / Applications / Settings / Tools / Terminal / Info / Devices / License)
winpodx tray                      # Launch Qt system tray icon
winpodx config show               # Show current config
winpodx config set rdp.scale 140  # Change a config value
winpodx config import             # Import existing winapps.conf
```

`winpodx setup --customize` asks for a storage directory and an optional readable local Windows ISO after edition/language choices, then reviews both before creating the pod. Press Enter for the default storage directory and Microsoft ISO download; a fresh explicit storage target must be safe, writable, and empty. The equivalent non-interactive flags are `winpodx setup --storage-path /path/to/storage --win-iso /path/to/windows.iso`. Existing config or named-volume storage is never relocated or replaced through this wizard; a different storage choice is rejected with a pointer to `winpodx setup --migrate-storage` instead. The ISO choice applies to fresh Windows installs only.

`winpodx gui` first run uses the same choices in six pages: Welcome, Configuration, Prerequisites, Review, Install, and Finish. Prerequisites check the backend, RAM, disk, storage, and optional ISO you just selected. Reinstall from Tools keeps backend, storage, and installation media fixed, and the destructive confirmation happens only after review. A selected local ISO does not by itself make the install fully offline.

### Running an existing VM offline from removable media

A Linux live ISO, including one made by cloning an installed Linux system,
is not a self-contained WinPodX VM. The Linux host still needs KVM and the
container engine; the engine needs its local dockur image; and Windows
needs a writable VM disk. A desktop shortcut cannot supply any of these.

For offline use, prefer a normal Linux installation on a writable external
drive. For a live environment, use a persistent system overlay or a live image
with the host tools and WinPodX launcher preinstalled. Persisting only XDG
directories is not enough: keep the container engine, FreeRDP and other system
packages, WinPodX and its launcher (the script installer uses
`~/.local/bin/winpodx-app`, `~/.local/bin/winpodx-run`, and the
`~/.local/bin/winpodx` symlink to it), and the desktop entries.
Also persist the engine's image store, WinPodX config and data, and the VM disk.
Use a Linux filesystem supported by the backend, with enough free space, and
mount it at the same path between boots.

Keep VM storage outside the `/media` and `/run/media` trees that FreeRDP can
share with Windows by default. If storage must be there, set
`rdp.media_drive_enabled = false` before connecting so the guest cannot
access the VM image through `\\tsclient\media`.

While online, finish Windows setup and install and test your Windows apps.
If Linux itself runs under Hyper-V, confirm nested virtualization exposes
`/dev/kvm` to Linux. A bare-metal live boot needs virtualization enabled
in firmware instead.

Reboot that same environment with the Internet disconnected and run
`winpodx doctor --quick`, then `winpodx pod start --wait` before testing the
shortcut. Local RDP does not require Internet access, but Windows apps that
need online services or licensing may still need it. Do not distribute a
cloned ISO containing Windows data, credentials, or the WinPodX agent token.

### Reclaim disk space

With the managed Windows guest and its WinPodX agent running, delete files
you no longer need, then run `winpodx install compact-disk`. Windows sends
discard requests for unused blocks on C:. The virtual disk size and its
partitions stay unchanged. If your guest driver, image, and host filesystem
support discard, this can reduce the space the image takes on the host.
For a bind-mounted raw image,
compare `du -h /path/to/storage/data.img` before and after; `ls -lh` reports
the unchanged logical size.

The command reports the elapsed time and waits up to 900 seconds by default;
use `--timeout SECONDS` to change the wait, up to 21600 seconds (six hours).
Exit code `2` means the trim may still be queued or running.
Rerun `winpodx install compact-disk` to check the same operation (exit `0`
for success, `1` for an error). A saved result includes
its recording time and is available even if the same container has been paused
or stopped. If the container was removed or restarted, the previous outcome
is unknown.

WinPodX blocks unattended pause, stop, and disk auto-grow for at most six
hours from the original launch. Rejoining does not extend that protection;
after it expires, the command checks status once without blocking idle
actions. Stopping the pod yourself releases protection when WinPodX next
checks the container.

## Qt6 GUI tour

Launch with `winpodx gui`. The Qt6 desktop app uses a Windows 11 Settings-style NavigationView with Fluent light and dark styling. It follows the system color scheme; set `WINPODX_COLOR_SCHEME=light` or `WINPODX_COLOR_SCHEME=dark` before launch to override it for that process. The font order is Segoe UI Variable, Segoe UI, bundled Selawik, then the desktop default. Selawik ships with WinPodX, so it needs no system font package.

At normal widths the navigation pane is 320 px wide. Below 1100 px it collapses to a 48 px icon rail. Use the hamburger button to expand it; the expanded pane overlays the page and closes when you select a page or click outside it. The custom title bar provides minimize, maximize, close, drag, and double-click maximize. Set `WINPODX_NATIVE_TITLEBAR=1` before launch to use the window manager's native decorations instead.

The pages are:

| Page | What it does |
|------|--------------|
| **Dashboard** | Pod-state hero with Start and Stop, RAM, CPU, and disk rings, quick actions, running apps, pinned tiles, and a reverse-open toggle |
| **Applications** | Start Menu app tiles with category counts, search, grid or list display, and context actions |
| **Settings** | SettingsCard groups for RDP Connection, Hardware, Windows Update, Integration, Localization, and Danger zone; the header Save button gains a dirty dot after edits |
| **Tools** | Pod Management and system action rows, disabled with an explanation while the pod is stopped, plus RDP Sessions |
| **Terminal / Logs** | Command and log view with the existing safe command controls |
| **Info** | About, Copy diagnostics, and Health |
| **Devices** | USB and PCI groups with totals for discovered and assigned devices, filtering, and a risky-PCI flag; PCI changes still need a guest restart and confirmation |
| **License** | License text and acknowledgements |

`winpodx launch` opens a compact Start-style flyout for Windows apps. The system tray (`winpodx tray`) remains the lighter-weight alternative for pod controls, the current app launcher, USB switching, maintenance, and running RDP sessions.

### Tray auto-spawn + UNRESPONSIVE recovery (v0.5.5)

Since v0.5.5 the tray spawns itself automatically from the GUI window and from CLI subcommands (except `setup` / `gui` / `launch` / `tray`), so a user who only ever runs `winpodx app run` still gets the system-tray indicator + the UNRESPONSIVE auto-recovery driver. A flock under `$XDG_RUNTIME_DIR/winpodx/tray.lock` prevents stacked instances when the user manually re-launches the tray.

The tray context menu starts with **Open Dashboard** (one-click to the main GUI window). App entries, **Full Desktop**, and double-clicking the tray icon run the same readiness preflight as CLI app launches: a stopped pod is started and RDP readiness is awaited before the session opens. This work happens in the background, notifications are delivered on the Qt thread, and failures are recorded in the log instead of blocking silently.

**Quit WinPodX** confirms first, then stops accepting new launches and waits for pending readiness and pod work to finish without freezing the GUI. Only then does it stop the pod and the reverse-open listener, close dashboard processes, and exit, so a launch that was already waiting on readiness cannot bring the pod back after Quit.

To launch the tray at every login, open the GUI → Settings → tick **"Launch WinPodX tray at login (system tray icon + idle-stall auto-recovery)"**. The toggle writes / removes `~/.config/autostart/winpodx-tray.desktop` via the XDG autostart spec; portable across KDE / GNOME / XFCE / Cinnamon. The file is the source of truth — you can also drop it by hand to opt out without launching the GUI. Toggle applies immediately; no Save Settings click needed.

The tray watches the pod state every 30 s. On a `RUNNING → UNRESPONSIVE` transition (container alive long enough that an RDP-port miss can't be confused with a fresh boot) it fires a desktop notification and spawns a background worker that asks the agent to cycle Windows `TermService`. On recovery a "Pod recovered" notification fires; on failure a "needs manual restart" notification points at `winpodx pod restart`. While `install.sh` is running its `[3/4]` / `[4/4]` Sysprep + OEM-reboot phases, the marker file `~/.config/winpodx/.install_in_progress` suppresses the recovery path so genuine install-time RDP gaps don't fire spurious notifications.

## Back up a managed Windows VM

WinPodX manages one local VM. It does not yet have an archive import or
snapshot command. For a cold backup:

1. Close the Windows apps. Run `winpodx pod stop`, then verify the guest is
   stopped with `winpodx pod status` and quit the WinPodX GUI and tray.
   Do not allow app launch, autostart, or another container to start the VM
   during the copy.
2. Copy the complete WinPodX config and data directories, not just the main
   disk image. The defaults are `~/.config/winpodx` and `~/.local/share/winpodx`;
   substitute your XDG config and data roots if set. If `pod.storage_path`
   points outside the data directory, copy that whole directory separately.
   It contains the VM disk, firmware state, and any other guest disks. If an
   older installation uses a Podman named volume, you can first run
   `winpodx setup --migrate-storage`, then stop the VM again. For a Docker
   named volume, use the stopped-volume procedure below instead.

   For a remote pod (`pod.ssh_host`), the disk, firmware state and OEM payload
   are on the pod host: copy `~/.local/share/winpodx` and `~/.config/winpodx/oem`
   there (after `winpodx pod stop`, which stops the container on the pod host).
   The same two directories on this machine hold only app definitions, icons and
   reverse-open state, and still belong in the backup. Storage migration between
   layouts is not available for a remote pod.
3. Copy the storage to a private backup on a filesystem that supports sparse
   files, using e.g. `rsync -aS` or GNU `cp -a --sparse=always`. Keep the
   backup encrypted or otherwise protected: it contains Windows data,
   credentials, and the agent token.
   Before treating the backup as complete, verify that it contains the
   primary disk image (typically `data.img` or `data.qcow2`) and compare it
   with the source, for example with `cmp` while the VM is still stopped.

For a same-host recovery, stop the guest and quit the GUI/tray again. Keep
the existing directories aside and restore to their original paths, so
the compose mounts and credentials still match. On Btrfs, recreate the
empty storage directory and run `chattr +C /path/to/storage` **before**
copying the image back, even if storage is under the data directory.
The image must be created inside the NoCoW directory; setting the flag
after the copy does not convert existing data. Verify the guest and its
apps before discarding the old copy. Moving to another host also requires
matching the backend, image architecture, and paths and regenerating
host-specific desktop entries.

### Legacy Docker named volumes

Keep the guest and any other containers using the volume stopped throughout
the copy. On the local Docker host, identify the actual named volume mounted
at `/storage`:

```bash
docker inspect --format '{{range .Mounts}}{{if eq .Destination "/storage"}}{{.Type}} {{.Name}}{{end}}{{end}}' winpodx-windows
docker volume inspect --format '{{.Mountpoint}}' VOLUME_NAME
```

Use your configured container name if different. The first command should
show `volume` followed by its name; a `bind` mount uses the directory
procedure above. This method applies to an ordinary local Docker volume
whose mountpoint is accessible on the daemon host. With the privileges
needed to read the mountpoint and preserve ownership, copy its entire
contents into a separate private backup directory using `rsync -aS`
(include a trailing `/` on the source mountpoint). Verify the backed-up
disk as above; copying only the WinPodX XDG directories omits this disk.

To restore, keep any existing data backed up. Use the volume name expected
by the restored Compose configuration (`docker volume create VOLUME_NAME`
if it is missing), inspect its mountpoint again, and copy the verified
backup contents into that **empty** mountpoint with ownership preserved.
On Btrfs, apply `chattr +C` to the empty mountpoint before copying. Do not
merge a backup into a populated volume or start the VM before the copy
has completed.

## Host device passthrough

Pass a host USB or (non-GPU) PCI device through to the Windows guest (#286). Three surfaces drive the same backend:

* **CLI** — `winpodx device list` shows each host device + its attach state; `winpodx device attach <id>` / `winpodx device detach <id>` move one in or out.
* **GUI Devices page** — USB and PCI device groups with filters, assignment state, and attach or detach actions.
* **System tray** — a USB switcher submenu (#300) for one-click attach / detach of host USB devices.

USB devices redirect live through usbredir — no restart needed, and a privilege prompt may appear so the host helper can open the device. A PCI device is boot-added and only becomes visible after a guest restart, so the attach is guarded by a safety confirmation; pass `--force` on the CLI (or confirm the dialog in the GUI) to proceed. The legacy `pod.usb_live` key is still accepted but no longer gates usbredir.

Before assigning a PCI card, enable the host IOMMU and prepare a device
that is safe to take away from Linux. WinPodX does not bind PCI devices to
`vfio-pci` on the host. Check all devices in the IOMMU group before
proceeding: other group members may also need to be detached from their
host drivers, even though WinPodX only adds the explicitly assigned
devices to Windows. Do not use a group that contains your boot disk
controller, active network adapter, or the GPU driving your desktop.

`pod.usb_live = true` enables an optional raw `/dev/bus/usb` bind mount. If that directory is unavailable, for example inside an Incus/LXC container, compose generation skips the mount and prints a warning to stderr and the log. Windows VM setup can continue when its other prerequisites, including KVM and TUN access, are met. The default stays `true`; `false` still disables the mount without a warning. PCI passthrough keeps its device nodes and required SELinux settings. This guard applies when compose is regenerated; upgrading the host package does not rewrite an existing compose file.

## Bare-metal compatibility mode (hide the hypervisor)

Some software refuses to run in a VM. For example, some Nvidia GPU drivers report **code 43** during GPU passthrough when they detect KVM. `cfg.pod.disguise_level` (#246) hides the KVM/QEMU signature from the guest so it presents as a physical PC. It has **three levels, default `balanced`**:

| Level | What it does | Performance |
|-------|--------------|-------------|
| `off` | No disguise — an honest VM. | Best (and most compatible) |
| `balanced` (default) | Clears the CPUID hypervisor bit + KVM signature, mirrors the host's SMBIOS/DMI, adds synthetic sensor descriptors, and advertises a bare-metal-looking disk size. | No measurable cost |
| `max` | Everything in `balanced` **plus** emulated virtual hardware — disk → SATA (AHCI), network → e1000 (`MTU=1500`), GPU → std VGA, no virtio-rng — and `HV=N`. This removes the virtio (`VEN_1AF4`) / QXL (`VEN_1B36`) PCI IDs and the `vioscsi`/`viostor`/`netkvm` drivers that give a KVM guest away. (`MTU=1500` is required so dockur omits the `host_mtu=` flag that an e1000 NIC rejects.) **Requires a wipe + reinstall** (changing the boot-disk controller makes the existing install unbootable), so switching into/out of `max` prompts a strong confirmation and reinstalls Windows from scratch. | **Significantly slower** — emulated disk + NIC have much lower throughput than virtio, and Hyper-V enlightenments are off |

```bash
winpodx config set pod.disguise_level off        # honest VM
winpodx config set pod.disguise_level balanced   # default — free hiding, auto-applies a container recreate
winpodx config set pod.disguise_level max        # maximum hiding (emulated HW, slower; saved but not auto-applied)
# off <-> balanced auto-apply a container recreate. Switching into/out of `max` changes the
# virtual hardware, so it needs a destructive reinstall — apply it with:
winpodx pod recreate --wipe-storage              # WIPES Windows, reinstalls on the new hardware
```

You can also pick the level in the GUI: **Settings → Bare-metal compatibility**. Switching between `off` and `balanced` recreates the container while preserving the Windows disk; switching into or out of `max` rebuilds the virtual hardware and requires the destructive reinstall above.

**Advanced — patched-QEMU image (`winpodx disguise build-image`):** a couple of VM markers live in QEMU's compiled-in strings (ACPI OEM `BOCHS`, disk model `QEMU HARDDISK`) that command-line args can't reach. Run `winpodx disguise build-image` — it builds a custom dockur image whose QEMU has those strings patched to **your host's real vendor + disk model** (read from `/sys`, no root, nothing committed; ~20–40 min compile, local image only), then sets `cfg.pod.disguise_image` so `max` uses it. winpodx ships only the patch recipe (`packaging/qemu-disguise/`), never a patched binary. PCI vendor IDs are deliberately left alone (spoofing them breaks dockur's virtio-serial). See that directory's README.

**Not an anti-cheat bypass.** This compatibility mode only changes the VM signatures visible to software that refuses to run in a VM. It does **not** defeat kernel-mode anti-cheat (EAC / BattlEye / Vanguard) — those anchor on hardware attestation (TPM + Secure Boot) and VM-exit timing the guest can't spoof — and bypassing online-game anti-cheat violates the game's ToS.

The disk bump is gated: the dockur disk is sparse, so a larger advertised size costs ~0 host space up front, but winpodx only raises it when the host has enough free space for the target plus a 10 GiB reserve. On a small host it leaves the disk as-is and logs a warning. The legacy `disguise_hypervisor = false` key still works — it maps to `off`.

> **This is not an anti-cheat bypass.** It is signature-level only and does **not** defeat kernel-mode anti-cheat (EAC / BattlEye / Vanguard). Bypassing anti-cheat in online games violates their terms of service and risks a ban — winpodx does not support that use.

## Multi-monitor

Native Wayland RemoteApps using SDL3 FreeRDP advertise each connected monitor automatically. `rdp.multimon` controls the strategy:

| `cfg.rdp.multimon` | Effect |
|---|---|
| `span` (default) | Automatic discrete monitor layout on SDL3 Wayland; request `/span` on the legacy path |
| `multimon` | Explicitly request FreeRDP's `/multimon` mode |
| `off` | Use the legacy path without a multi-monitor flag; SDL3 otherwise advertises all outputs automatically |

### Use one monitor for a RemoteApp

On the X11/XWayland client, `/span` presents all displays to Windows as one wide monitor. To use just one monitor for an app, set `multimon = "off"` in that app's profile; leave the global setting unchanged.

List monitor IDs using the same FreeRDP client you use to launch the app:

- Native: `xfreerdp /list:monitor` (or `xfreerdp3 /list:monitor`).
- Flatpak: `flatpak run --command=xfreerdp com.freerdp.FreeRDP /list:monitor`.

Add or update the `[rdp]` section of that app's `app.toml` under `${XDG_DATA_HOME:-$HOME/.local/share}/winpodx/discovered/<app>/` (or `winpodx/apps/<app>/` for a user profile, which takes precedence):

```toml
[rdp]
multimon = "off"
extra_flags = "/monitors:1"
```

Use one ID from the client's list, not the Linux display settings' monitor number. On Wayland, `off` selects the legacy client for this app and requires working XWayland. Reopen the RemoteApp for the change to take effect. This limits the RDP session to one monitor but does not guarantee where the Linux window manager places the local window.

If you want to keep both monitors and maximize on just one, try `multimon` instead on X11. If pointer input is offset on a layout with a screen left of or above the primary, test with the primary at the top-left. FreeRDP has had [RAIL input bugs on such layouts](https://github.com/FreeRDP/FreeRDP/issues/10373); `off` remains the one-monitor alternative.

This setting is for RemoteApps; it does not change the Full Desktop monitor layout.

## Health checks

`winpodx doctor` checks the install source, dependencies, KVM / rootless setup, backend and ports, config / pending state, desktop entries, container health, guest agent, and OEM drift. It prints each finding with details and a suggested fix:

```
=== WinPodX doctor ===

  [OK]   FreeRDP available
  [OK]   KVM device available
  [OK]   compose provider available
  [OK]   container is healthy
  [OK]   guest agent /health responding
  [OK]   guest version current

Summary: all checks passed.
```

Status legend: `OK` / `WARN` (informational, exit 0) / `FAIL` (exit 1). Use `--json` for a machine-readable array of findings.

## Changing the Windows password

Use `winpodx rotate-password` — never reuse `winpodx setup` for this. The two have very different effects on an already-running install:

| Command | Host config (`winpodx.toml`) | Windows guest account |
|---|---|---|
| `winpodx rotate-password` | Updated atomically (with rollback on failure) | Updated via Windows-side change mechanism |
| `winpodx setup` (rerun) | Preserved as-is (since v0.5.5) | Not touched |
| `winpodx setup` (fresh install, no prior config) | Generated / prompted | Applied on first boot via dockur `USERNAME`/`PASSWORD` env vars |

Manual and automatic rotation update the Windows autologon secret only if autologon is already enabled for the same local account. Rotation does not enable autologon or change `AutoLogonCount`. If synchronization fails, leave the VM running and resolve the error before rebooting. The pending rotation is retained so the next app launch can retry synchronization before saving the credential.

Re-running `winpodx setup` to bump cores / RAM / `win_version` is safe and will not touch your credentials. On pre-v0.5.5 releases the wizard reprompted for the password every run and silently overwrote `winpodx.toml` — but dockur honors the password env var only on first boot, so the host config desynced from the Windows guest account and the next RDP launch failed with `LOGON_FAILED_BAD_PASSWORD`.

### Recovering from a desynced password (pre-v0.5.5 lockout)

If you ran `winpodx setup` on an older release and can no longer log in:

1. **Restore the old password** if you still have it (in a `winpodx.toml` backup, your password manager, or your shell history):
   ```bash
   winpodx config set rdp.password '<old-password>'
   winpodx pod start
   winpodx rotate-password
   ```
2. **Otherwise**, the only path is `winpodx uninstall --purge` + reinstall, which loses any in-Windows state (installed apps, documents, settings). Make a fresh `winpodx setup` your first step after reinstall, then never touch the password through `setup` again — use `rotate-password`.

## Performance tuning profile

`pod.tuning_profile` defaults to `"auto"` and controls WinPodX's Windows-on-KVM tuning for a managed pod. Check the `[Tuning]` block in `winpodx setup` or `winpodx info`, or open **Settings → Performance Tuning → Detection summary (this host)** in the GUI. The summary reports detected capabilities and the resolved profile; it does not inspect the running QEMU process. A `yes` is not proof that a tuning is active in the guest.

```
[Tuning]
  invtsc:        yes   (intel)
  io_uring:      yes   (kernel 6.18, need >= 5.6)
  hugepages:     no    (sysctl vm.nr_hugepages)
  dedicated:     yes
  nested_kvm:    yes   (/sys/module/kvm_*/parameters/nested)

  Profile: auto
    +invtsc:        yes
    io_uring aio:   yes
    hugepages:      no
    CPU pinning:    yes
    platform_tick:  yes
    no balloon:     yes
    hv-* + no-hpet: yes
    virtio-rng:     yes
    nested virt:    yes
    hv-evmcs:       yes
```

Profiles:

| `tuning_profile` | What it does |
|---|---|
| `auto` (default) | Select supported WinPodX tuning, including nested virtualization when the host exposes it. Recommend CPU pinning and no balloon only when the `dedicated_host` heuristic passes. |
| `performance` | Like `auto`, but recommend CPU pinning and no balloon regardless of the `dedicated_host` result. It does not apply either setting or bypass capability checks. |
| `safe` | Select the conservative guest settings, including `+invtsc` when supported and the Windows `platform_tick` tweak. Do not request nested virtualization. |
| `off` | Disable optional WinPodX profile settings. Independent compatibility safeguards and base-image defaults still apply. Use this when troubleshooting a tuning interaction. |
| `manual` | Same shape as `safe`; reserved for future per-knob overrides. |

### What each tuning does

* **`+invtsc`** — exposes invariant TSC so Windows uses TSC as the clock source instead of HPET (lower IRQ overhead).
* **`hv-*` enlightenments + `-no-hpet`** (#245) — tells Windows it's running under a paravirtualised hypervisor. Cuts spinlock / VM-exit overhead on every workload; doubly noticeable on multi-vCPU guests. `hv-spinlocks=0x1fff` is the upstream-recommended retry budget.
* **`virtio-rng-pci` backed by `/dev/urandom`** (#245) — fills the Windows entropy pool quickly on first boot so CryptoAPI / TLS handshakes don't stall waiting for kernel randomness.
* **`+vmx` / `+svm` nested virt** (#245) — auto-enabled when `/sys/module/kvm_intel/parameters/nested` or `kvm_amd` reads `Y`. Required for Hyper-V / WSL2 / Docker Desktop inside the Windows guest. No effect when the host kernel hasn't opted in.
* **`hv-evmcs`** (#245) — Intel-only nested-VMCS optimisation, paired with `+vmx`. Zero overhead when the guest doesn't run nested VMs.
* **`io_uring` AIO** — kernel ≥ 5.6 disk I/O backend; lower latency than legacy threads.
* **Hugepages** — backs the QEMU memory with 2 MB pages. Requires `vm.nr_hugepages` reserved on the host (WinPodX does not auto-reserve).
* **CPU pinning, explicit hugepage backing, and `io_uring`** — the profile reports capabilities or recommendations for these settings, but WinPodX does not select them in `compose.yaml`. The base image makes its own disk I/O choices. WinPodX requests `BALLOONING=N` for every profile.

The pinned x86_64 base image already defaults to [one virtual CPU socket](https://github.com/qemus/qemu/blob/v7.48/src/config.sh#L14) and uses an [IOThread for supported virtio block and SCSI devices](https://github.com/qemus/qemu/blob/v7.48/src/disk.sh#L697-L711) outside legacy Windows boot mode. These are base-image defaults, not effects of selecting `performance`.

### Changing the profile on an existing pod

Run `winpodx config set pod.tuning_profile performance` (or choose another profile). This regenerates the managed pod's compose file and recreates a running pod right away (Windows disk preserved); a stopped pod picks up the new file on its next start. `winpodx pod start --tuning performance` does not change `winpodx.toml` or update an existing `compose.yaml`. If no compose file exists, the flag affects the generated file, which remains on disk after the run.

### Items that require host-side setup (not auto-applied)

* **Hugepages.** WinPodX detects reserved pages but does not reserve them or configure QEMU to use them. Reserving pages alone does not enable explicit hugepage backing for the pod.
* **CPU pinning.** The `dedicated` flag checks whether the host has at least twice the configured vCPU count idle and twice the configured VM memory in total RAM (`MemTotal`), not currently available RAM. It does not check QEMU's CPU affinity. WinPodX does not change host scheduling.
* **VFIO GPU passthrough.** Out of scope for the RDP-based WinPodX architecture. (Non-GPU USB / PCI device passthrough *is* supported — see "Host device passthrough" below.) If you need bare-metal GPU performance, run your own GPU-passthrough Windows VM (for example with libvirt / virt-manager) and point WinPodX at its RDP endpoint using the `manual` backend.

## Configuration

Config file: `~/.config/winpodx/winpodx.toml` (auto-created, `0600` permissions)

```toml
[rdp]
user = "WPX-User"
password = ""                # Auto-generated random password
password_updated = ""        # ISO 8601 timestamp
password_max_age = 7         # Days before auto-rotation (0 = disable)
ip = "127.0.0.1"
port = 3390
scale = 100                  # Auto-detected from your DE
dpi = 0                      # Windows DPI % (0 = auto)
multimon = "span"            # Multi-monitor RAIL: span | multimon | off
freerdp_source = "auto"      # Prefer SDL3 for Wayland RemoteApp; native | flatpak to opt out
media_drive_enabled = true    # false = do not expose host removable media as \\tsclient\media
extra_flags = ""             # Additional FreeRDP flags (allowlisted); e.g.
                             #   "+multitouch" — touchscreen / stylus / pen
                             #   passthrough into Windows apps (#623)
                             #   "-gfx" — legacy GDI path (RAIL render workaround)

[pod]
backend = "podman"
win_version = "11"                               # 11 | 10 | ltsc11 | ltsc10 | iot11 | tiny11 | tiny10 | 2025 | 2022 | 2019 | 2016 — see ARCHITECTURE.md for custom ISOs
keyboard = ""                                    # Empty = host-detected; also mapped to the FreeRDP session layout (/kbd:layout)
cpu_cores = 4
ram_gb = 6
tuning_profile = "auto"                          # auto | performance | safe | off | manual
vnc_port = 8007
auto_start = false                               # Opt-in login auto-start: tray starts the pod on login (toggle via `winpodx autostart on|off|status`)
idle_timeout = 0                                 # Seconds before auto-suspend (0 = disabled)
idle_action = "pause"                            # pause = free CPU / keep RAM; stop = free RAM / cold boot next launch
boot_timeout = 300                               # Seconds to wait for first-boot unattended install
image = "ghcr.io/dockur/windows@sha256:..."      # Release-pinned official image (override for an air-gapped mirror)
usb_live = true                                  # Legacy compatibility key; live USB now uses usbredir — see `winpodx device`
# disguise_level = "balanced"                    # Bare-metal mode: off | balanced (default, free hiding) | max (Hyper-V off, slower) — Nvidia code-43 / VM-hostile apps; not an anti-cheat bypass (#246)
home_share = ""                                  # Empty = whole Home; otherwise expose only this directory as \\tsclient\home
max_sessions = 25                                # Concurrent RemoteApp sessions (clamped to 1-50)
disk_size = "64G"                                # Virtual disk size passed to dockur (grows via `install grow-disk`)
disk_autogrow = true                             # Auto-grow C: when it fills past the threshold (idle only)
disk_autogrow_threshold_pct = 80                 # Used-% that triggers an auto-grow (50-99)
disk_autogrow_target_free_pct = 30               # Grow is sized to restore this much free (not a flat step)
disk_autogrow_increment = "32G"                  # Grow granularity / minimum step
disk_max_size = ""                               # Optional hard ceiling; empty = bounded only by host free space
guest_autosync = true                            # After a host upgrade, push updated guest artifacts in (no reinstall)

[ui]
language = "auto"                                # UI language: auto | en | ko | zh | ja | de | fr | it (auto = host locale, falls back to English; change via `winpodx language` or GUI Settings)

[desktop]
mime_associations = true                         # Discovered apps offer their real file types in the file manager's "Open with" (#545); never set as the default handler
mime_icons = false                               # Opt in to Windows document icons for registered file types; does not choose default apps
full_app_scan = false                            # false = Start-Menu-only discovery (clean menu, folder-grouped); true = also scan registry App Paths / Chocolatey / Scoop / all UWP (#581) — for portable apps with no Start Menu entry

[reverse_open]
enabled = true                                   # Default since v0.5.0
allowlist = []                                   # Empty = all discovered apps
denylist = []                                    # Apps to exclude from the manifest

[logging]
level = "INFO"                                   # DEBUG | INFO | WARNING | ERROR | CRITICAL | RAW — RAW = DEBUG + pod logs (podman logs -f) interleaved in GUI Terminal
```

Edit via `winpodx config set <key> <value>` or directly with your editor — TOML is parsed via the stdlib on Python 3.11+ (`tomli` on 3.10).

`rdp.media_drive_enabled` defaults to `true` for compatibility. Set it to `false` to omit FreeRDP's `/drive:media,...` mapping, preventing mounted host removable storage from appearing at `\\tsclient\media` in the guest. This does not change raw USB device passthrough.

Fresh aarch64 setups use the matching `ghcr.io/dockur/windows-arm@sha256:...` package. A non-empty `pod.image` is preserved across upgrades, including Docker Hub pins and private mirrors; run `winpodx setup --update-image` only when you explicitly want the latest official GHCR image.
