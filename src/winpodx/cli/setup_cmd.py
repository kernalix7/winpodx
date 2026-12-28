# SPDX-License-Identifier: MIT
"""Interactive setup wizard, no external dependencies."""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from winpodx.cli.disguise import build_disguise_image, disguise_image_is_stale
from winpodx.core.compose import (
    _build_compose_content,
    _build_compose_template,
    _find_oem_dir,
    _yaml_escape,
)
from winpodx.core.compose import generate_compose as _generate_compose
from winpodx.core.compose import generate_password as _generate_password
from winpodx.core.config import Config
from winpodx.core.i18n import tr
from winpodx.core.pod.remote import runtime_env
from winpodx.core.storage_migration import DEFAULT_STORAGE_RELPATH
from winpodx.utils.agent_token import ensure_agent_token, stage_token_to_oem
from winpodx.utils.compat import import_winapps_config
from winpodx.utils.deps import check_all, find_podman_compose
from winpodx.utils.paths import config_dir

if TYPE_CHECKING:
    import subprocess

    from winpodx.setup_wizard.storage import StorageValidationError

COMPOSE_TIMEOUT_DEFAULT_SECS = 1800
COMPOSE_TIMEOUT_ENV_VAR = "WINPODX_COMPOSE_TIMEOUT_SECS"

__all__ = [
    "_build_compose_content",
    "_build_compose_template",
    "_container_exists_on_backend",
    "_ensure_oem_token_staged",
    "_find_oem_dir",
    "_generate_compose",
    "_generate_password",
    "_heal_missing_container_if_needed",
    "_resolve_credentials",
    "_yaml_escape",
    "handle_rotate_password",
    "handle_setup",
]


def _compose_timeout_secs() -> int | None:
    """Return compose command timeout seconds, or None for no timeout."""
    raw_timeout = os.environ.get(COMPOSE_TIMEOUT_ENV_VAR)
    if raw_timeout is None:
        timeout = COMPOSE_TIMEOUT_DEFAULT_SECS
    else:
        try:
            timeout = int(raw_timeout)
        except ValueError:
            timeout = COMPOSE_TIMEOUT_DEFAULT_SECS

    if timeout < 0:
        timeout = COMPOSE_TIMEOUT_DEFAULT_SECS
    if timeout == 0:
        return None
    return timeout


class ComposeTimeoutError(RuntimeError):
    """A compose command exceeded the configured compose timeout.

    Subclasses ``RuntimeError`` so existing callers that treat compose
    failures as ordinary errors (the GUI recreate phase renders
    ``str(exc)``) keep working. ``handle_setup`` converts it to a clean
    exit message so a timeout never surfaces as a raw
    ``subprocess.TimeoutExpired`` traceback (#903).
    """


def _compose_timeout_text(timeout: float | None) -> str:
    """Render a compose timeout for user-facing messages."""
    if timeout is None:
        return tr("no cap")
    return f"{timeout:g}s"


def _timeout_exc_text(exc: "subprocess.TimeoutExpired") -> str:
    """Return whatever output ``subprocess.run`` captured before the timeout."""
    parts: list[str] = []
    for stream in (exc.output, exc.stderr):
        if stream is None:
            continue
        if isinstance(stream, bytes):
            stream = stream.decode("utf-8", errors="replace")
        parts.append(stream)
    return "".join(parts)


def _compose_timeout_error(
    exc: "subprocess.TimeoutExpired", *, phase: str, backend: str
) -> ComposeTimeoutError:
    """Report where compose timed out without echoing provider output."""
    output = _timeout_exc_text(exc)
    lowered = output.lower()
    pulling = any(
        hint in lowered
        for hint in (
            "trying to pull",
            "pulling",
            "copying blob",
            "getting image source signatures",
        )
    )
    if pulling:
        detail = tr(
            "The captured output contains image pull activity, but does not "
            "establish whether the pull or a later step stalled."
        )
    else:
        detail = tr(
            "The command did not finish within the limit; its captured output "
            "does not show an image pull in progress."
        )
    message = tr(
        "Compose timed out after {timeout} while {phase}.\n"
        "{detail}\n"
        "If the first image pull is progressing slowly, rerun the same setup "
        "command with WINPODX_COMPOSE_TIMEOUT_SECS=3600. A value of 0 disables "
        "the timeout.\n"
        "Check `{backend} info` and `{backend} ps -a` to see whether the "
        "container runtime is responsive and a container was created."
    ).format(
        timeout=_compose_timeout_text(exc.timeout),
        phase=phase,
        detail=detail,
        backend=backend,
    )
    return ComposeTimeoutError(message)


def _ensure_oem_token_staged() -> None:
    """Generate the host token and stage it into the OEM bind mount.

    Both the host-side ``~/.config/winpodx/agent_token.txt`` and the
    container-side ``<oem_dir>/agent_token.txt`` are written with mode
    0600. dockur copies ``/oem/*`` into ``C:\\OEM\\`` at first boot;
    ``agent.ps1`` then reads ``C:\\OEM\\agent_token.txt`` to bind its
    listener with bearer auth.

    Errors during OEM staging are non-fatal: the host token is still
    generated, and a warning is printed so the user can investigate.
    """
    ensure_agent_token()
    try:
        oem_dir = Path(_find_oem_dir())
        if oem_dir.exists():
            stage_token_to_oem(oem_dir)
    except OSError as e:
        print(tr("  warning: could not stage agent token to OEM dir ({error})").format(error=e))


def _ask(prompt: str, default: str = "") -> str:
    """Prompt for input, returning default on EOF for non-TTY environments."""
    try:
        return input(prompt).strip() or default
    except EOFError:
        return default


def _update_image_pin() -> int:
    """Pull the architecture's official GHCR image, resolve its digest, pin
    cfg.pod.image to it, and regenerate compose.yaml. Returns the
    process exit code (0 on success, non-zero on failure).

    Cost on next ``pod start``: container recreate (volume preserved,
    ~30 s, no ISO redownload). Idempotent: if the resolved digest
    matches the current pin, prints a no-op message and returns 0.
    """
    import shutil
    import subprocess

    from winpodx.core.config import Config

    cfg = Config.load()
    if cfg.pod.backend not in ("podman", "docker"):
        print(
            tr("--update-image only supports podman/docker (got {backend}).").format(
                backend=repr(cfg.pod.backend)
            )
        )
        return 2

    backend = cfg.pod.backend
    if not shutil.which(backend):
        print(tr("`{backend}` not found in PATH.").format(backend=backend))
        return 2

    # Pick the upstream tag matching host architecture. aarch64 hosts
    # (Raspberry Pi 5, Ampere, Graviton, …) get the Windows-on-ARM
    # image; everything else gets the x86_64 build. See
    # ``core/config.py:_default_pod_image`` for the matching rule on
    # fresh installs.
    import platform as _platform

    if _platform.machine() == "aarch64":
        upstream_repo = "ghcr.io/dockur/windows-arm"
    else:
        upstream_repo = "ghcr.io/dockur/windows"
    upstream_tag = f"{upstream_repo}:latest"

    print(tr("Pulling {tag}...").format(tag=upstream_tag))
    try:
        subprocess.run(
            [backend, "pull", upstream_tag],
            check=True,
            env=runtime_env(cfg),
        )
    except subprocess.CalledProcessError as e:
        print(tr("FAIL: pull exit={rc}").format(rc=e.returncode))
        return 3

    # Resolve the now-local image's repo-digest. RepoDigests is a list
    # of `<repo>@sha256:...` references — select only the exact GHCR
    # repository so an alias from another registry cannot become the pin.
    print(tr("Resolving image digest..."))
    try:
        result = subprocess.run(
            [
                backend,
                "image",
                "inspect",
                upstream_tag,
                "-f",
                "{{json .RepoDigests}}",
            ],
            check=True,
            capture_output=True,
            text=True,
            env=runtime_env(cfg),
        )
    except subprocess.CalledProcessError as e:
        print(
            tr("FAIL: image inspect exit={rc}: {stderr}").format(
                rc=e.returncode, stderr=e.stderr.strip()
            )
        )
        return 3

    import json

    try:
        digests = json.loads(result.stdout.strip()) or []
    except json.JSONDecodeError:
        digests = []
    pinned = next(
        (
            digest
            for digest in digests
            if isinstance(digest, str) and digest.startswith(f"{upstream_repo}@sha256:")
        ),
        None,
    )
    if not pinned:
        print(tr("FAIL: no usable digest in RepoDigests={digests}").format(digests=repr(digests)))
        return 3

    if cfg.pod.image == pinned:
        print(tr("Image already pinned to {pinned}. Nothing to do.").format(pinned=pinned))
        return 0

    print(tr("Old pin: {pin}").format(pin=cfg.pod.image))
    print(tr("New pin: {pin}").format(pin=pinned))
    cfg.pod.image = pinned
    cfg.save()

    # Moving the pin strands the patched image on the OLD dockur, and booting
    # that combination makes dockur reinstall Windows from scratch. This is the
    # one place a rebuild belongs: the user explicitly asked to move the pin,
    # unlike an app launch where a surprise 20-40 min compile is unacceptable.
    if cfg.pod.disguise_max and disguise_image_is_stale(cfg) is True:
        print(
            tr(
                "Hardened mode is on and the patched-QEMU image was built against "
                "the previous dockur. Rebuilding it for the new pin -- this compiles "
                "QEMU and takes ~20-40 minutes. Leaving it stale would make dockur "
                "reinstall Windows from scratch on the next start."
            )
        )
        if not build_disguise_image(cfg, on_line=print):
            print(
                tr(
                    "FAIL: patched-image rebuild failed. The pin is now {pin}, but "
                    "compose was NOT regenerated so the pod still runs the old one. "
                    "Fix the build, then run `winpodx disguise build-image`."
                ).format(pin=pinned)
            )
            return 3

    try:
        from winpodx.core.compose import generate_compose

        generate_compose(cfg)
    except Exception as e:  # noqa: BLE001
        print(tr("FAIL: compose.yaml regenerate ({error})").format(error=e))
        return 3

    print(
        tr(
            "OK: cfg.pod.image + compose.yaml updated.\n"
            "Next `winpodx pod start` recreates the container with the new image\n"
            "(~30 s, storage volume preserved — no ISO redownload, no Sysprep)."
        )
    )
    return 0


# --- #767: make an ignored --storage-path / --win-iso impossible to miss ------
#
# Root cause of #767: a user who deletes winpodx.toml but leaves the leftover
# podman named volume from an earlier attempt lands in Case 2 below, where the
# explicit --storage-path can't be honoured (relocating an existing install is
# --migrate-storage's job). The old one-line note scrolled off before the
# "Setup Complete" banner, so the VM silently stayed on the old disk and a
# custom --win-iso was ignored. These helpers escalate the ignore to a framed
# banner; handle_setup also re-prints it right before the final banner so it
# survives scrollback. They change VISIBILITY only -- the storage-decision
# semantics (relocation still needs --migrate-storage) are unchanged.


def _print_prominent_warning(lines: list[str]) -> None:
    """Print a framed, hard-to-miss warning block (blank line + '!' bars)."""
    bar = "!" * 64
    print()
    print(bar)
    for line in lines:
        print(line)
    print(bar)
    print()


def _storage_ignored_warning(requested: Path | str, current: str) -> list[str]:
    """Warning body for an explicit --storage-path that could not be applied (#767)."""
    return [
        tr("WARNING: --storage-path was NOT applied."),
        tr("  Requested:    {path}").format(path=requested),
        tr("  Still in use: {current}").format(current=current),
        tr(
            "  An existing winpodx install was found. Deleting winpodx.toml does "
            "not move existing storage or remove a leftover podman volume."
        ),
        tr(
            "  To relocate it, run: winpodx setup --migrate-storage --migrate-storage-target {path}"
        ).format(path=requested),
        tr(
            "  For a genuinely fresh start, remove the old volume first "
            "(or `winpodx uninstall --purge`)."
        ),
    ]


def _win_iso_skipped_warning(iso_path: Path | str) -> list[str]:
    """Warning body for an explicit --win-iso that could not be staged (#767)."""
    return [
        tr("WARNING: --win-iso was NOT staged; Windows will download instead."),
        tr("  ISO: {path}").format(path=iso_path),
        tr(
            "  Staging needs the bind-mount storage layout, but this install is "
            "on the legacy named volume (no host directory to copy the ISO into)."
        ),
        tr("  Run `winpodx setup --migrate-storage` first, then re-pass --win-iso."),
    ]


def _decide_storage_mode(
    cfg: Config, *, non_interactive: bool, explicit_target: Path | None = None
) -> list[str] | None:
    """Resolve ``cfg.pod.storage_path`` for the about-to-be-generated compose.

    See the call site in ``handle_setup`` for the three-case decision.
    Mutates ``cfg`` in place; the caller saves + regenerates compose.

    ``explicit_target`` (``winpodx setup --storage-path`` / install.sh
    ``--storage-dir``, #646) picks the bind-mount location for a *fresh*
    install — e.g. a roomier partition. It gets the same fresh-target prep
    (mkdir + btrfs NoCoW) as the default path. SSD detection happens later at
    compose time. Relocating an *existing* install is out of scope here —
    that's ``--migrate-storage``.

    ``non_interactive`` is accepted for call-site symmetry with the rest of the
    setup helpers but is not consulted here; the decision is the same batch or
    interactive. Returns the framed-warning body (for handle_setup to re-print
    before the final banner, #767) when an explicit target had to be ignored,
    else ``None``.
    """
    if cfg.pod.backend not in ("podman", "docker"):
        return None
    if explicit_target is not None and not explicit_target.is_absolute():
        print(tr("Storage directory must be absolute: {path}").format(path=explicit_target))
        raise SystemExit(1)

    # Case 1: already set explicitly. Trust the user. If they passed a
    # --storage-path that differs from the configured location, it can't be
    # honoured here (that's --migrate-storage) -- surface it loudly (#767).
    if cfg.pod.storage_path:
        if explicit_target is not None:
            try:
                same = (
                    Path(cfg.pod.storage_path).expanduser().resolve()
                    == explicit_target.expanduser().resolve()
                )
            except OSError:
                same = str(explicit_target) == cfg.pod.storage_path
            if not same:
                warning = _storage_ignored_warning(explicit_target, cfg.pod.storage_path)
                _print_prominent_warning(warning)
                return warning
        return None

    from winpodx.core.storage_migration import (
        default_target_path,
        get_volume_mountpoint,
        resolve_named_volume,
    )
    from winpodx.utils.btrfs import detect_path_fs, disable_cow_on_path

    # Case 2: returning user with an existing named volume. Don't touch
    # compose mode (stays named-volume); just warn if they're on btrfs.
    # Probe both the compose-prefixed (`winpodx_winpodx-data`) and bare
    # (`winpodx-data`) names so we don't silently misclassify the user
    # as "fresh install" when their compose-managed volume lives under
    # the prefixed name.
    resolved = resolve_named_volume(cfg.pod.backend)
    if resolved is not None:
        if explicit_target is not None:
            # The existing location IS the named volume, so any explicit target
            # "differs" -- always surface the ignore prominently (#767).
            warning = _storage_ignored_warning(
                explicit_target, tr("existing {volume} volume").format(volume=repr(resolved))
            )
            _print_prominent_warning(warning)
            return warning
        mp = get_volume_mountpoint(cfg.pod.backend, resolved)
        if mp is not None and detect_path_fs(mp) == "btrfs":
            print()
            print(
                tr("  Note: existing {volume} volume is on btrfs ({mp}).").format(
                    volume=repr(resolved), mp=mp
                )
            )
            print(tr("    btrfs Copy-on-Write fragments the Windows raw disk image and"))
            print(tr("    slows pod recreates. To migrate to a NoCoW bind mount, run:"))
            print("        winpodx setup --migrate-storage")
            print(tr("    (~5-10 min, preserves the Windows install)"))
            print()
        return None

    # Case 3: fresh install. Pick the bind-mount path (the user's
    # --storage-path if given, else the per-user default), create the
    # directory, and disable CoW if it's on btrfs BEFORE the volume gets
    # populated by the next compose-up.
    from winpodx.core.pod import remote

    if remote.is_remote(cfg):
        # The disk lives on the pod host: nothing to inspect or create here,
        # and ``~`` is resolved there when compose is generated.
        if explicit_target is None:
            cfg.pod.storage_path = "~/" + DEFAULT_STORAGE_RELPATH
        else:
            cfg.pod.storage_path = str(explicit_target)
        print(
            tr("  Windows storage: {path} (on pod host {host})").format(
                path=cfg.pod.storage_path, host=cfg.pod.ssh_host
            )
        )
        return None
    target = explicit_target if explicit_target is not None else default_target_path()
    try:
        occupied = target.exists() and (not target.is_dir() or any(target.iterdir()))
        if target.is_symlink() or occupied:
            print(tr("Storage directory must be empty: {path}").format(path=target))
            raise SystemExit(1)
    except OSError as exc:
        print(tr("Storage directory is not accessible: {path}").format(path=target))
        raise SystemExit(1) from exc
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(tr("Cannot create storage directory {path}: {error}").format(path=target, error=e))
        raise SystemExit(1) from e

    fs = detect_path_fs(target)
    if fs == "btrfs":
        status, detail = disable_cow_on_path(target)
        if status == "disabled":
            print(tr("  btrfs detected — applied chattr +C on {path}").format(path=target))
            print(tr("    Windows raw disk image will be NoCoW from first boot."))
        elif status == "already_off":
            # silent — already done in a previous setup run
            pass
        elif status == "failed":
            print(
                tr("  Note: btrfs detected but chattr +C failed ({detail}).").format(detail=detail)
            )
            print(tr("    Pod will work, but VM disk operations may be slow."))
            print(tr("    You can retry manually: chattr +C"), target)
    cfg.pod.storage_path = str(target)

    return None


def _stage_win_iso(cfg: Config, iso_path: str | None) -> list[str] | None:
    """Stage a user-provided Windows ISO as dockur's ``<storage>/custom.iso`` (#647).

    MUST run after :func:`_decide_storage_mode` (so ``storage_path`` is
    resolved) and BEFORE ``_recreate_container`` does ``compose up`` — dockur's
    ``findFile()`` looks for ``custom.iso`` the moment the container boots, so
    the ISO has to already be in place or dockur downloads Windows anyway
    (the #647 bug: install.sh staged it *after* the container had started).

    Reflink-copies where the filesystem supports it (btrfs/xfs → instant, no
    extra space). No-op on the legacy named-volume layout (no host storage dir);
    when the user *explicitly* passed ``--win-iso`` on that layout the skip is
    surfaced as a framed warning (#767) and returned so handle_setup can
    re-print it before the final banner.
    """
    if not iso_path:
        return None
    import shutil
    import subprocess

    from winpodx.core.pod import remote

    if remote.is_remote(cfg):
        warning = [
            tr(
                "A local Windows ISO cannot be staged on a remote pod; dockur will "
                "download Windows on {host} instead."
            ).format(host=cfg.pod.ssh_host)
        ]
        _print_prominent_warning(warning)
        return warning
    src = Path(iso_path).expanduser()
    if not src.is_file():
        print(tr("--win-iso: no such file: {path}").format(path=src))
        raise SystemExit(1)
    try:
        with src.open("rb"):
            pass
    except OSError as exc:
        print(tr("--win-iso: unreadable file: {path}").format(path=src))
        raise SystemExit(1) from exc
    storage = (cfg.pod.storage_path or "").strip()
    if not storage:
        # #767: --win-iso was explicitly passed (iso_path is truthy) but staging
        # can't happen without the bind-mount layout. Make it impossible to miss
        # rather than a one-line note that scrolls off before the banner.
        warning = _win_iso_skipped_warning(src)
        _print_prominent_warning(warning)
        return warning
    storage_dir = Path(storage).expanduser()
    storage_dir.mkdir(parents=True, exist_ok=True)
    dst = storage_dir / "custom.iso"
    if src.resolve() == dst.resolve():
        print(tr("--win-iso: already staged at {dst}").format(dst=dst))
        return None
    if dst.exists() or dst.is_symlink():
        print(tr("--win-iso: refusing to overwrite existing {dst}").format(dst=dst))
        raise SystemExit(1)
    print(tr("Staging local ISO → {dst} (dockur installs from it; no download)…").format(dst=dst))
    try:
        # reflink where supported (btrfs/xfs); falls back to a full copy.
        subprocess.run(["cp", "--reflink=auto", str(src), str(dst)], check=True)
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        shutil.copyfile(src, dst)
    gib = dst.stat().st_size / (1024**3)
    print(tr("  Local ISO staged ({gib:.1f} GB).").format(gib=gib))
    return None


def _handle_migrate_storage(args: argparse.Namespace) -> int:
    """Move storage from the legacy ``winpodx-data`` named volume to a host
    bind mount, applying ``chattr +C`` automatically on btrfs.

    Returns the process exit code (0 ok / 2 misconfig / 3 runtime fail).
    See :mod:`winpodx.core.storage_migration` for the full sequence.
    """

    from winpodx.core.storage_migration import (
        MigrationPlan,
        default_target_path,
        execute_migration,
        plan_migration,
    )

    cfg = Config.load()

    # Build pre-flight plan or surface a clear error.
    target_override = getattr(args, "migrate_storage_target", None)
    target = Path(target_override).expanduser() if target_override else default_target_path()

    plan_or_error = plan_migration(cfg, target=target)
    if isinstance(plan_or_error, str):
        print(tr("--migrate-storage: {detail}").format(detail=plan_or_error))
        return 2

    plan: MigrationPlan = plan_or_error

    # User confirmation unless --yes (acked) was passed. Migration moves
    # tens of gigabytes of disk + recreates the pod; we don't want to
    # surprise anyone.
    print()
    print(tr("Storage migration plan:"))
    print(tr("  Source:  podman volume {volume}").format(volume=repr(plan.source_volume)))
    print(
        tr("           {mountpoint}  (~{size_gib} GiB)").format(
            mountpoint=plan.source_mountpoint,
            size_gib=plan.source_size_bytes // (1 << 30),
        )
    )
    print(tr("  Target:  {path}  (fs={fs})").format(path=plan.target_path, fs=plan.target_fs))
    if plan.chattr_will_run:
        print(tr("  chattr:  +C will run on the target (btrfs NoCoW for new files)"))
    if plan.free_bytes_target >= 0:
        print(
            tr("  Free:    {free_gib} GiB available at target").format(
                free_gib=plan.free_bytes_target // (1 << 30)
            )
        )
    print()
    print(tr("Cost: rsync -aS of the entire volume. ~5-10 min on NVMe; longer on"))
    print(tr("spinning rust. The pod is stopped for the duration."))
    print()

    if not getattr(args, "yes", False) and not getattr(args, "non_interactive", False):
        if not _ask(tr("Proceed? (y/N): ")).lower().startswith("y"):
            print(tr("Aborted."))
            return 0

    print(tr("\nMigrating..."))
    result = execute_migration(cfg, plan, start_pod=True)
    if result.status == "ok":
        print(tr("OK: {detail}").format(detail=result.detail))
        return 0
    print(tr("FAIL: {detail}").format(detail=result.detail))
    return 3


def _container_exists_on_backend(cfg: Config) -> bool:
    """Return True if the container named ``cfg.pod.container_name`` exists.

    Uses ``<backend> ps -a --format '{{.Names}}'`` rather than a richer
    backend probe so the check works even when libpod is wedged. Any
    subprocess error is treated as "unknown" → returns False so the
    caller's recovery path runs (recreating an already-present container
    is idempotent — ensure_ready / start_pod just no-op on a healthy pod).
    """
    import subprocess

    backend = cfg.pod.backend
    if backend not in ("podman", "docker"):
        return False
    try:
        result = subprocess.run(
            [backend, "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=runtime_env(cfg),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    names = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    return cfg.pod.container_name in names


def _heal_missing_container_if_needed(cfg: Config) -> None:
    """Recreate the container if config exists but container is gone.

    The "half-uninstalled" state: a previous ``uninstall.sh`` (or some
    external cleanup) removed the podman/docker container but kept
    ``winpodx.toml`` + ``compose.yaml``. Without this guard the next
    step in install.sh (``pod wait-ready``) fails with
    ``Error: no such container ...`` and the user has to do a
    ``--purge`` reinstall to recover. ``ensure_ready`` regenerates the
    container from the existing compose.yaml idempotently.
    """
    from winpodx.core.pod import PodState, pod_status

    try:
        state = pod_status(cfg).state
    except Exception as e:  # noqa: BLE001
        print(tr("  warning: could not probe pod state: {error}").format(error=e))
        state = None

    if state in (PodState.STOPPED, PodState.ERROR, None) and not _container_exists_on_backend(cfg):
        print(
            tr(
                "  Container '{container}' is missing — "
                "creating it from existing config + compose.yaml."
            ).format(container=cfg.pod.container_name)
        )
        try:
            from winpodx.core.provisioner import ensure_ready

            ensure_ready(cfg)
        except Exception as e:  # noqa: BLE001
            print(tr("  WARNING: could not start pod: {error}").format(error=e))
            print(tr("  Try a full reinstall: uninstall.sh --purge then install.sh"))


def _resolve_credentials(cfg: Config, *, non_interactive: bool, config_existed: bool) -> None:
    """Set cfg.rdp user/password/ip for the current setup run.

    Three branches:
    * `non_interactive=True` — generate fresh credentials. Used by install.sh
      and the no-config path.
    * `config_existed=True` and cfg already carries credentials — preserve
      them. Re-running `winpodx setup` to bump cores/RAM must not silently
      overwrite the working password: dockur's USERNAME/PASSWORD env vars
      only apply on first boot, so a new password in the host config would
      desync from the Windows guest account and lock the user out (#216).
    * fresh interactive install — prompt for user / password / ip.
    """
    from datetime import datetime, timezone

    if non_interactive:
        cfg.rdp.user = "WPX-User"
        cfg.rdp.password = _generate_password()
        cfg.rdp.password_updated = datetime.now(timezone.utc).isoformat()
        cfg.rdp.ip = "127.0.0.1"
        return

    if config_existed and cfg.rdp.user and cfg.rdp.password:
        print(
            tr(
                "Existing credentials for user {user} preserved. "
                "Use `winpodx rotate-password` to change the Windows password."
            ).format(user=repr(cfg.rdp.user))
        )
        return

    cfg.rdp.user = _ask(tr("Windows username [WPX-User]: "), default="WPX-User")
    import getpass

    try:
        entered_pw = getpass.getpass(tr("Windows password (Enter for random): "))
    except EOFError:
        entered_pw = ""
    cfg.rdp.password = entered_pw or _generate_password()
    cfg.rdp.password_updated = datetime.now(timezone.utc).isoformat()
    if cfg.pod.backend == "manual":
        cfg.rdp.ip = _ask(tr("Windows IP address: "))
    else:
        cfg.rdp.ip = _ask(tr("Windows IP [127.0.0.1]: "), default="127.0.0.1")


def _prompt_edition_locale_tuning(cfg: Config) -> None:
    """Wizard prompts for the knobs the GUI Settings page exposes but the
    CLI wizard historically skipped (#255 PR 7): Windows edition, UI
    language, regional format, keyboard layout, and the host tuning
    profile. Each reaches dockur as an env var and only takes effect on
    the initial Windows install. Enter accepts the shown default.
    """
    print(tr("\n--- Edition / locale / tuning (Enter = keep default) ---"))

    # Windows edition. The prompt hint is derived from WIN_VERSION_LABELS so
    # adding/removing a curated edition lights up here automatically.
    from winpodx.core.config import known_win_version_codes

    _editions_hint = ", ".join(known_win_version_codes())
    edition = _ask(
        tr("Windows edition ({editions}) [{default}]: ").format(
            editions=_editions_hint, default=cfg.pod.win_version
        ),
        default=cfg.pod.win_version,
    )
    cfg.pod.win_version = edition

    # These three default to empty in the config, meaning "detect from the
    # host at compose time" (#791). Show what that detection produces rather
    # than an empty bracket, so the user confirms a real value — and store it,
    # since a value they were shown and accepted should not later change
    # because they logged in under a different locale.
    from winpodx.utils.locale import detect_install_locale

    detected_language, detected_region, detected_keyboard = detect_install_locale()

    # UI language (dockur LANGUAGE env). Full English name, e.g. "English",
    # "German", "Korean". dockur maps it to the matching ISO at download.
    language_default = cfg.pod.language or detected_language
    cfg.pod.language = _ask(
        tr("Windows UI language [{default}]: ").format(default=language_default),
        default=language_default,
    )

    # Regional format (dockur REGION env). BCP-47, e.g. en-US, en-GB,
    # ko-KR. en-001 = "English (World)", the fallback when the host locale
    # is not one dockur accepts.
    region_default = cfg.pod.region or detected_region
    cfg.pod.region = _ask(
        tr("Regional format (BCP-47, e.g. en-US) [{default}]: ").format(default=region_default),
        default=region_default,
    )

    # Keyboard layout (dockur KEYBOARD env). BCP-47, e.g. en-US, de-DE.
    keyboard_default = cfg.pod.keyboard or detected_keyboard
    cfg.pod.keyboard = _ask(
        tr("Keyboard layout (BCP-47, e.g. en-US) [{default}]: ").format(default=keyboard_default),
        default=keyboard_default,
    )

    # Host tuning profile (#215 / #245). auto = detect + apply every safe
    # KVM tweak the host supports; performance = auto + force CPU pinning
    # / no-balloon; safe = Tier-1 only; off = dockur defaults; manual =
    # reserved.
    tuning = (
        _ask(
            tr("Tuning profile (auto/performance/safe/off/manual) [{default}]: ").format(
                default=cfg.pod.tuning_profile
            ),
            default=cfg.pod.tuning_profile,
        )
        .strip()
        .lower()
    )
    if tuning in ("auto", "performance", "safe", "off", "manual"):
        cfg.pod.tuning_profile = tuning
    else:
        print(
            tr("  unknown profile {profile}, keeping {current}").format(
                profile=repr(tuning), current=repr(cfg.pod.tuning_profile)
            )
        )

    # Re-run validation so any normalization (win_version casing, etc.)
    # lands before compose generation.
    cfg.pod.__post_init__()


_STORAGE_ERROR_MESSAGES = {
    "occupied": "Storage directory must be empty: {path}",
    "unwritable": "Storage directory is not writable: {path}",
    "inaccessible": "Storage directory is not accessible: {path}",
    "iso_not_file": "Local ISO is not a file: {path}",
    "iso_unreadable": "Local ISO is not readable: {path}",
}


def _report_storage_validation_error(exc: StorageValidationError) -> None:
    """Translate a validator rejection into the CLI's user-facing message."""
    if exc.key in ("existing_storage", "existing_iso"):
        print(
            tr(
                "Existing guest storage will not be moved or replaced. "
                "Use `winpodx setup --migrate-storage` to relocate it; "
                "a local ISO is only for a fresh Windows install."
            )
        )
        return
    template = _STORAGE_ERROR_MESSAGES.get(exc.key)
    if template is not None:
        print(tr(template).format(path=exc.path))
        return
    # relative / symlink / unsafe all collapse to the generic invalid-path note.
    print(tr("Invalid storage directory: {path}").format(path=exc.path))


def _prompt_storage_and_iso(
    cfg: Config, args: argparse.Namespace, *, config_existed: bool
) -> tuple[Path | None, str | None]:
    """Collect and review first-install storage and ISO choices before writing anything.

    Validation is delegated to :func:`winpodx.setup_wizard.storage.
    validate_storage_choices` (the shared, Qt-free helper) so the CLI and the
    upcoming GUI wizard enforce one contract. This function owns only the
    prompts, the review block, the ``SystemExit`` boundary, and the
    confirmation -- it never writes to the filesystem.
    """
    from winpodx.core.storage_migration import default_target_path, resolve_named_volume
    from winpodx.setup_wizard.storage import (
        ExistingInstall,
        StorageValidationError,
        validate_storage_choices,
    )

    storage_arg = getattr(args, "storage_path", None)
    iso_arg = getattr(args, "win_iso", None)
    current = Path(cfg.pod.storage_path).expanduser() if cfg.pod.storage_path else None
    volume = resolve_named_volume(cfg.pod.backend) if current is None else None
    storage_default = current or (f"named volume {volume}" if volume else default_target_path())

    storage_answer = _ask(
        tr("Windows storage directory (Enter = {default}): ").format(
            default=storage_arg or storage_default
        )
    )
    iso_answer = _ask(
        tr("Local Windows ISO (optional, Enter = {default}): ").format(
            default=iso_arg or tr("download from Microsoft")
        )
    )
    selected_storage = storage_answer or storage_arg
    selected_iso = iso_answer or iso_arg
    from winpodx.core.pod import remote

    remote_pod = remote.is_remote(cfg)
    try:
        if remote_pod:
            # A pod-host path: nothing on this machine to expand or validate.
            target = Path(selected_storage) if selected_storage else None
            iso_path = None
        else:
            target = Path(selected_storage).expanduser() if selected_storage else None
            iso_path = Path(selected_iso).expanduser() if selected_iso else None
    except (OSError, RuntimeError) as exc:
        print(tr("Invalid storage or ISO path: {error}").format(error=exc))
        raise SystemExit(1) from exc
    if remote_pod and selected_iso:
        print(
            tr(
                "A local Windows ISO cannot be staged on a remote pod; dockur will download "
                "Windows on {host} instead."
            ).format(host=cfg.pod.ssh_host)
        )

    print(tr("\nStorage / Windows ISO review:"))
    print(tr("  Storage: {path}").format(path=target or storage_default))
    print(
        tr("  ISO: {source}").format(
            source=iso_path or tr("download from Microsoft (fresh installs only)")
        )
    )
    print(tr("  Existing guest storage? Relocate only with `winpodx setup --migrate-storage`."))

    # A live install is anything the guest already sits on: a saved config, the
    # configured bind mount, or a leftover named volume (#767). Passing that as
    # ``existing`` makes the shared helper reject a *different* target / any ISO.
    has_existing = config_existed or current is not None or volume is not None
    existing = ExistingInstall(storage=current, named_volume=volume) if has_existing else None

    # On a genuinely fresh install, validate the implicit default target the
    # installer will create, even when the user accepted it with Enter.
    validation_storage = target
    if validation_storage is None and existing is None:
        validation_storage = default_target_path()

    if remote_pod:
        print(
            tr("  Windows storage: {path} (on pod host {host})").format(
                path=validation_storage or tr("named volume"), host=cfg.pod.ssh_host
            )
        )
    else:
        try:
            validate_storage_choices(validation_storage, iso_path, existing=existing)
        except StorageValidationError as exc:
            _report_storage_validation_error(exc)
            raise SystemExit(1) from exc

    if _ask(tr("Proceed with these choices? (Y/n): "), default="y").lower() not in (
        "y",
        "yes",
    ):
        raise SystemExit(1)
    return target, str(iso_path) if iso_path is not None else None


def _run_full_provision(
    cfg: Config,
    on_progress: Callable[[str, str], None] | None = None,
    *,
    require_agent: bool = False,
) -> str | None:
    """Drive the post-container-create provisioning so a standalone
    `winpodx setup` finishes like a complete install instead of stopping at
    "container created".

    0.6.0 item B: this is now a thin wrapper over the single source of truth
    ``core.provisioner.finish_provisioning`` (the same chain ``winpodx
    provision``, migrate, and pending.resume run). The manual per-stage
    assembly that used to live here — wait-ready, apply-fixes, discovery,
    reverse-open — moved into the helper, parameter-gated. We pass the same
    parameters the old inline code used: 3600s wait, soft agent settle
    (require_agent=False by default for established setups), discovery
    with five retries for non-timeout transient failures, reverse-open gated
    on cfg.reverse_open.enabled.

    ``on_progress(stage, detail)`` is forwarded directly to
    ``finish_provisioning`` so GUI callers (e.g. ``SetupWorker``) receive
    stage/detail updates without re-implementing the chain.  CLI callers
    that pass ``None`` (the default) get the same console ``print`` output
    they always did.

    Skipped for non-podman/docker backends (the helper short-circuits too).

    Returns a translated deferral message when setup must not report success
    (readiness timeout, or discovery that failed). ``None`` means the caller
    may print the success banner. A completed scan that found zero apps is
    still success: the warning below is the signal, not a deferral.
    """
    if cfg.pod.backend not in ("podman", "docker"):
        return None

    print("\n" + "=" * 40)
    print(tr(" Provisioning Windows (first boot)"))
    print("=" * 40)
    print(tr("First install downloads ~7.5GB ISO + runs Sysprep + OEM apply."))
    print(tr("This can take ~5-10 min (longer on slow connections).\n"))

    from winpodx.core.provisioner import finish_provisioning

    def _on_progress_cli(stage: str, detail: str) -> None:
        print(tr("  [{stage}] {detail}").format(stage=stage, detail=detail))
        if on_progress is not None:
            try:
                on_progress(stage, detail)
            except Exception:  # noqa: BLE001
                pass

    def _rich_wait(_cfg: Config, timeout: int) -> bool:
        # Interactive `winpodx setup` shows the same live download/boot
        # progress (clean self-erasing line, not verbose) the pre-0.6.0
        # _run_full_provision had via `_wait_ready(3600, show_logs=True)`.
        # Injected so core/provisioner stays cli-free.
        from winpodx.cli.pod import _wait_ready

        # GUI-only forwarding: route each live log line to the outer
        # on_progress callback under the "wait_ready" stage.  We must NOT
        # route through _on_progress_cli because that prints and would
        # duplicate stdout.  Swallow callback exceptions (best-effort).
        def _fwd(line: str) -> None:
            if on_progress is not None:
                try:
                    on_progress("wait_ready", line)
                except Exception:  # noqa: BLE001
                    pass

        try:
            _wait_ready(timeout, show_logs=True, verbose=False, on_log=_fwd)
            return True
        except SystemExit as exc:
            return exc.code in (0, None)

    raw_results = finish_provisioning(
        cfg,
        wait_timeout=3600,
        require_agent=require_agent,
        with_reverse_open=getattr(cfg.reverse_open, "enabled", False),
        with_discovery=True,
        retries=5,
        on_progress=_on_progress_cli,
        wait_fn=_rich_wait,
    )

    from winpodx.utils.pending import add_step

    wait_ready = raw_results.get("wait_ready")
    discovery_value = raw_results.get("discovery", "")
    discovery = discovery_value if isinstance(discovery_value, str) else ""
    if wait_ready == "timeout":
        add_step("wait_ready")
        add_step("discovery")
        print(
            tr(
                "\n  wait-ready did not complete. Remaining steps will "
                "auto-resume on your next `winpodx app run` / `winpodx gui`."
            )
        )

    # #753: discovery can complete "successfully" while finding zero apps (or
    # fail outright) without the overall provisioning chain reporting a
    # failure -- finish_provisioning treats it as best-effort. Without this,
    # setup prints the generic "complete" banner even when the Windows app
    # menu is going to be empty, and the user has no idea why.
    if discovery.startswith("failed:") or discovery == "0 apps":
        print(
            tr(
                "\n  WARNING: Windows app discovery did not find any applications "
                "({detail}). The Windows app menu may be empty. Run "
                "`winpodx app refresh` once the guest has fully settled to retry."
            ).format(detail=discovery)
        )
    if wait_ready == "timeout":
        return tr(
            "Windows is still installing. Setup will resume automatically "
            "the next time you open WinPodX. Do not launch apps until the "
            "Windows desktop appears."
        )
    if discovery.startswith("failed:"):
        add_step("discovery")
        detail = discovery.removeprefix("failed:").strip()
        lowered = detail.lower()
        boot_delay = any(
            marker in lowered
            for marker in (
                "timeout",
                "unavailable",
                "unreachable",
                "connection refused",
                "pod_not_running",
            )
        )
        if boot_delay:
            return tr(
                "Windows app discovery did not finish because the guest is not "
                "ready yet. Setup will retry automatically the next time you "
                "open WinPodX."
            )
        return tr(
            "Windows app discovery failed ({detail}). This may be a permanent "
            "guest-script failure, not a boot delay. Check the guest, then run "
            "`winpodx app refresh`."
        ).format(detail=detail)
    return None


_PRESET_POD_FIELDS = (
    "cpu_cores",
    "ram_gb",
    "win_version",
    "language",
    "region",
    "keyboard",
    "timezone",
    "tuning_profile",
    "disk_size",
)


def apply_setup_presets(cfg: Config, args: argparse.Namespace) -> list[str]:
    """Apply explicitly-supplied setup answers over the host-detected defaults.

    The interactive wizard collects these with ``input()``, which needs a tty.
    A caller that already has the answers -- the Qt setup wizard, or a scripted
    ``winpodx setup`` -- supplies them here instead, so both routes converge on
    the same downstream install rather than growing a second implementation.

    Only attributes present AND non-None on ``args`` are applied; everything
    else keeps the tier recommendation. Returns the field names applied.
    """
    applied: list[str] = []
    for field in _PRESET_POD_FIELDS:
        value = getattr(args, field, None)
        if value is None or value == "":
            continue
        setattr(cfg.pod, field, value)
        applied.append(field)
    user = getattr(args, "rdp_user", None)
    if user:
        cfg.rdp.user = user
        applied.append("rdp_user")
    if applied:
        cfg.pod.__post_init__()
        cfg.rdp.__post_init__()
    return applied


def handle_setup(
    args: argparse.Namespace,
    *,
    on_progress: Callable[[str, str], None] | None = None,
) -> None:
    """Run the setup wizard.

    ``on_progress(stage, detail)`` is an optional keyword-only callback for
    GUI callers (e.g. ``SetupWorker``).  It receives the same stage/detail
    pairs that ``finish_provisioning`` emits: ``backend``, ``wait_ready``,
    ``agent_settle``, ``apply_fixes``, ``discovery``, and ``reverse_open``.
    CLI callers omit it and receive the same ``print()`` output as before —
    backward compatibility is preserved.
    """
    import sys

    if getattr(args, "update_image", False):
        sys.exit(_update_image_pin())

    if getattr(args, "migrate_storage", False):
        sys.exit(_handle_migrate_storage(args))

    backend = args.backend

    # #255: ``winpodx setup`` defaults to non-interactive (auto). The
    # ``--customize`` flag opts into the wizard. ``--non-interactive``
    # is a deprecated alias kept for back-compat with install.sh and
    # other scripted callers; both interpretations resolve to the same
    # auto mode.
    customize = bool(getattr(args, "customize", False))
    non_interactive = not customize

    # Non-TTY stdin (pipe, /dev/null, CI) -> force non-interactive even
    # if --customize was passed: every input() call would otherwise
    # raise EOFError when defaults are read.
    if customize and not sys.stdin.isatty():
        non_interactive = True
        customize = False

    print(tr("=== WinPodX setup ===\n"))

    print(tr("Checking dependencies..."))
    # probe_daemons: verify the container backends actually answer, not just
    # that their CLI is on PATH (#395 — docker CLI present but DOCKER_HOST
    # pointed at a dead podman socket).
    deps = check_all(probe_daemons=True)
    # `kvm` is now part of check_all() (0.6.0 item D), so the inline probe
    # this block used to carry is gone -- the iteration below covers it.
    for name, dep in deps.items():
        if not dep.found:
            status = "MISSING"
        elif dep.daemon_reachable is False:
            status = "DAEMON DOWN"
        else:
            status = "OK"
        print(f"  {name:<15} [{status}] {dep.note}")

    # Display access is advisory, not a Windows installation prerequisite.
    from winpodx.display.x11 import resolve_x11_environment

    x11 = resolve_x11_environment()
    if x11.env.get("DISPLAY"):
        status = "CONFIGURED"
        note = (
            tr("X11 display recovered from the Wayland session (not verified here).")
            if x11.recovered
            else tr("X11 display configured (not verified here).")
        )
    else:
        status = "MISSING"
        note = tr(
            "Windows VM setup can continue without X11. RemoteApp needs an "
            "X11/XWayland bridge; see 'Wayland and X11' in docs/INSTALL.md."
        )
    print(f"  {'x11':<15} [{status}] {note}")

    print()

    existing = import_winapps_config()
    if existing and not non_interactive:
        answer = _ask(tr("Found existing winapps.conf. Import settings? (Y/n): ")).lower()
        if answer in ("", "y", "yes"):
            existing.save()
            print(tr("Config saved to {path}").format(path=Config.path()))
            return

    config_existed = Config.path().exists()
    if config_existed:
        cfg = Config.load()
        if non_interactive:
            print(tr("Existing config found at {path}, skipping setup.").format(path=Config.path()))
            # #341: an existing config IS a completed setup -- flip the
            # first-run flag here too. Without this, a config written before
            # the `initialized` flag existed (or any config with it still
            # False) makes the first-run prompt fire on *every* invocation:
            # the user picks "Auto", setup short-circuits on this branch,
            # returns without marking initialized, and the prompt comes back
            # next time. Persist only when it actually changes.
            # A targeted `winpodx setup --freerdp-source <x>` on an existing
            # config still persists the preference (this branch otherwise
            # short-circuits before the main apply below).
            _fr_src = getattr(args, "freerdp_source", None)
            _mm = getattr(args, "multimon", None)
            changed = False
            if not cfg.pod.initialized:
                cfg.pod.initialized = True
                changed = True
            if _fr_src and _fr_src != cfg.rdp.freerdp_source:
                cfg.rdp.freerdp_source = _fr_src
                cfg.rdp.__post_init__()
                changed = True
            if _mm and _mm != cfg.rdp.multimon:
                cfg.rdp.multimon = _mm
                cfg.rdp.__post_init__()
                changed = True
            if changed:
                cfg.save()
            # #767: unlike --freerdp-source / --multimon (applied just above),
            # --storage-path / --win-iso can't take effect on this existing-
            # config skip path -- they only apply to a fresh install / compose
            # regen. Passing them here used to be fully silent, leaving the VM
            # on the old disk with no signal. Surface it prominently.
            _storage_arg = getattr(args, "storage_path", None)
            _iso_arg = getattr(args, "win_iso", None)
            if _storage_arg or _iso_arg:
                lines = [tr("WARNING: an existing winpodx config was found; setup was skipped.")]
                if _storage_arg:
                    lines.append(
                        tr("  --storage-path {path} was NOT applied.").format(path=_storage_arg)
                    )
                    lines.append(
                        tr("  Deleting winpodx.toml does not move existing storage. To relocate:")
                    )
                    lines.append(
                        tr(
                            "    winpodx setup --migrate-storage --migrate-storage-target {path}"
                        ).format(path=_storage_arg)
                    )
                if _iso_arg:
                    lines.append(
                        tr(
                            "  --win-iso {path} was NOT staged; the existing install keeps "
                            "its disk."
                        ).format(path=_iso_arg)
                    )
                _print_prominent_warning(lines)
            _ensure_oem_token_staged()
            # Half-uninstalled detection. If cfg points at a podman/docker
            # pod but the container is gone (user did `uninstall.sh`
            # without --keep, or some external cleanup), the next step
            # in install.sh's flow (`pod wait-ready`) would fail with
            # "no such container". Trigger ensure_ready now so install.sh
            # has something to wait on. ensure_ready handles the compose
            # regeneration + container creation idempotently.
            if cfg.pod.backend in ("podman", "docker"):
                _heal_missing_container_if_needed(cfg)
            return
    else:
        cfg = Config()

    if backend or non_interactive:
        # Explicit --backend wins; non-interactive auto-picks via the same
        # priority + podman-version gate install.sh's Automatic-mode picker
        # uses, so post-install setup wizards and curl|bash agree on what
        # to run on Ubuntu 22.04 (#271) etc. See backend/select.choose_backend.
        from winpodx.backend.select import choose_backend

        cfg.pod.backend = choose_backend(prefer=backend, deps=deps)
    else:
        available = []
        if deps.get("podman") and deps["podman"].found:
            available.append("podman")
        if deps.get("docker") and deps["docker"].found:
            available.append("docker")
        available.append("manual")

        if len(available) == 1 and available[0] == "manual":
            print(tr("No container/VM backends found. Install podman or docker."))

        print(tr("Available backends: {backends}").format(backends=", ".join(available)))
        choice = _ask(
            tr("Select backend [{default}]: ").format(default=available[0]),
            default=available[0],
        )
        if choice in available:
            cfg.pod.backend = choice
        else:
            print(tr("Invalid choice: {choice}").format(choice=choice))
            raise SystemExit(1)

    if cfg.pod.backend == "manual":
        from winpodx.setup_wizard.host_state import require_preflight

        try:
            require_preflight(cfg, deps=deps)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            raise SystemExit(1) from None

    # Apply --win-version before the cfg is saved. PodConfig.__post_init__
    # normalises whitespace/case, rejects YAML-breaking characters, and
    # warns when the value is off the curated allowlist (it still passes
    # through to dockur — see #178). Re-run __post_init__ explicitly
    # because direct attribute assignment bypasses dataclass validation.
    win_version_arg = getattr(args, "win_version", None)
    if win_version_arg:
        cfg.pod.win_version = win_version_arg
        cfg.pod.__post_init__()

    # Persist the FreeRDP source preference (native / flatpak / auto) chosen in
    # install.sh Custom mode or via `winpodx setup --freerdp-source`. "auto"
    # (the default) prefers the Flatpak client when present; an explicit value
    # forces that client. RDPConfig.__post_init__ validates the value.
    freerdp_source_arg = getattr(args, "freerdp_source", None)
    if freerdp_source_arg:
        cfg.rdp.freerdp_source = freerdp_source_arg
        cfg.rdp.__post_init__()

    # Persist the multi-monitor RAIL strategy chosen via `winpodx setup
    # --multimon`. Defaults to "span" (RDPConfig default); an explicit value
    # overrides. RDPConfig.__post_init__ validates the value.
    multimon_arg = getattr(args, "multimon", None)
    if multimon_arg:
        cfg.rdp.multimon = multimon_arg
        cfg.rdp.__post_init__()

    _resolve_credentials(cfg, non_interactive=non_interactive, config_existed=config_existed)

    # #767: framed warnings for an explicitly-passed --storage-path / --win-iso
    # that had to be ignored. Collected from the storage/ISO helpers below and
    # re-printed right before the "Setup Complete" banner so they survive
    # scrollback (the mid-stream note used to be the only signal).
    _deferred_ignore_warnings: list[list[str]] = []

    if cfg.pod.backend in ("podman", "docker"):
        # v0.2.1: detect host specs and pick a tier preset (low/mid/high)
        # so defaults match the user's machine instead of always being
        # 4-core / 4 GB. Non-interactive mode applies the recommendation
        # directly; interactive mode shows it as the suggested default.
        from winpodx.core.pod import remote
        from winpodx.utils.specs import detect_host_specs, recommend_tier

        # Size the VM for the machine that will run it: this one, or the pod host.
        host = remote.host_specs(cfg) if remote.is_remote(cfg) else detect_host_specs()
        tier = recommend_tier(host) if host is not None else None
        if non_interactive:
            if tier is not None:
                cfg.pod.cpu_cores = tier.cpu_cores
                cfg.pod.ram_gb = tier.ram_gb
            apply_setup_presets(cfg, args)
        elif tier is None:
            print(tr("Cannot reach pod host {host} over ssh.").format(host=cfg.pod.ssh_host))
        else:
            print(
                tr(
                    "\nHost specs: {cpu_threads} CPU threads, "
                    "{ram_gb} GB RAM. Recommended tier: {label} "
                    "(VM: {cores} cores, {vm_ram} GB)."
                ).format(
                    cpu_threads=host.cpu_threads,
                    ram_gb=host.ram_gb,
                    label=tier.label,
                    cores=tier.cpu_cores,
                    vm_ram=tier.ram_gb,
                )
            )
            cpu_input = _ask(tr("CPU cores [{default}]: ").format(default=tier.cpu_cores))
            try:
                cfg.pod.cpu_cores = int(cpu_input) if cpu_input else tier.cpu_cores
            except ValueError:
                print(tr("Invalid number, using default: {default}").format(default=tier.cpu_cores))
                cfg.pod.cpu_cores = tier.cpu_cores
            ram_input = _ask(tr("RAM (GB) [{default}]: ").format(default=tier.ram_gb))
            try:
                cfg.pod.ram_gb = int(ram_input) if ram_input else tier.ram_gb
            except ValueError:
                print(tr("Invalid number, using default: {default}").format(default=tier.ram_gb))
                cfg.pod.ram_gb = tier.ram_gb

        # Timezone prompt (#254 phase 2). Empty input or empty
        # cfg.pod.timezone defers to autodetect at compose time. The
        # detection is cheap; we surface the resolved value here so
        # users can see what would land on the guest. Non-interactive
        # mode leaves cfg.pod.timezone alone (default "" -> autodetect).
        if not non_interactive:
            from winpodx.utils.locale import detect_timezone

            detected = detect_timezone()
            current = cfg.pod.timezone or detected
            tz_input = _ask(
                tr("Windows timezone (IANA name, e.g. Asia/Seoul) [{default}]: ").format(
                    default=current
                ),
                default=current,
            )
            # User answered with the same value we showed as default ->
            # store the detected IANA name explicitly so a later config
            # show / GUI display reflects the user's confirmation rather
            # than re-running detection every compose. Edge case: user
            # may have explicitly entered "" intending autodetect; the
            # _ask helper coerces that to the default, so we lose that
            # signal. Acceptable trade-off -- explicit autodetect is
            # available via the upcoming `winpodx config set
            # pod.timezone --auto` shorthand or hand-editing the TOML.
            cfg.pod.timezone = tz_input
            cfg.pod.__post_init__()

        # Edition / locale / tuning wizard (#255 PR 7 -- the knobs the
        # GUI Settings page already exposes, now reachable from the CLI
        # wizard too). All reach dockur as env vars and apply on the
        # initial Windows install that _recreate_container triggers
        # below. Non-interactive mode leaves the cfg defaults untouched.
        if not non_interactive and cfg.pod.backend in ("podman", "docker"):
            _prompt_edition_locale_tuning(cfg)

        _storage_path_arg = getattr(args, "storage_path", None)
        _iso_arg = getattr(args, "win_iso", None)
        if not non_interactive:
            _explicit_storage, _iso_arg = _prompt_storage_and_iso(
                cfg, args, config_existed=config_existed
            )
        else:
            _explicit_storage = Path(_storage_path_arg).expanduser() if _storage_path_arg else None

        from winpodx.setup_wizard.host_state import require_preflight

        try:
            require_preflight(cfg, storage_path=_explicit_storage, iso_path=_iso_arg, deps=deps)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            raise SystemExit(1) from None

        # Pick a storage mode for podman/docker before compose is
        # rendered. Three cases:
        #   1. cfg.pod.storage_path already set → keep it (returning user
        #      who already migrated, or someone setting it by hand).
        #   2. legacy named volume already present → leave storage_path
        #      empty so compose keeps using `winpodx-data`. We surface a
        #      warning if that volume is on btrfs so the user knows
        #      `winpodx setup --migrate-storage` is available.
        #   3. fresh install (no existing volume) → set storage_path to
        #      the per-user default `~/.local/share/winpodx/storage`,
        #      create the directory, and `chattr +C` on btrfs so the
        #      Windows raw disk image inherits NoCoW from day one.
        _w = _decide_storage_mode(
            cfg, non_interactive=non_interactive, explicit_target=_explicit_storage
        )
        if _w:
            _deferred_ignore_warnings.append(_w)

        # Stage a user-provided ISO into <storage>/custom.iso BEFORE compose up
        # so dockur picks it up instead of downloading Windows (#647). Must come
        # after _decide_storage_mode (storage_path resolved) + before
        # _recreate_container below.
        _w = _stage_win_iso(cfg, _iso_arg)
        if _w:
            _deferred_ignore_warnings.append(_w)

        # #395: bail out with an actionable message if the selected backend's
        # daemon isn't reachable, rather than letting compose fail with a
        # confusing "Cannot connect to the Docker daemon" traceback. `deps`
        # was probed with probe_daemons=True above.
        sel = deps.get(cfg.pod.backend)
        if sel is not None and sel.found and sel.daemon_reachable is False:
            print()
            print(
                tr("Cannot use the {backend} backend: {hint}").format(
                    backend=cfg.pod.backend, hint=sel.note
                )
            )
            print(
                tr(
                    "Fix the daemon (above) and re-run `winpodx setup`, or switch "
                    "backend with `winpodx config set pod.backend <podman|docker>`."
                )
            )
            raise SystemExit(1)

        _generate_compose(cfg)
        try:
            _recreate_container(cfg)
        except ComposeTimeoutError as exc:
            # #903: the timeout is actionable text now, not a raw
            # subprocess.TimeoutExpired traceback. SystemExit(str) prints the
            # message without a traceback and exits 1 (install.sh's
            # captured-output path reports the failure); the GUI SetupWorker
            # catches SystemExit and shows the same text.
            raise SystemExit(str(exc)) from None

    from winpodx.display.scaling import detect_raw_scale, detect_scale_factor

    detected_scale = detect_scale_factor()
    if detected_scale != 100:
        print(tr("\nDetected display scale: {scale}%").format(scale=detected_scale))
        cfg.rdp.scale = detected_scale

    raw = detect_raw_scale()
    detected_dpi = round(raw * 100)
    if detected_dpi > 100:
        print(tr("Detected Windows DPI: {dpi}%").format(dpi=detected_dpi))
        cfg.rdp.dpi = detected_dpi

    # #255: mark this install as initialized so the first-run prompt
    # doesn't fire again. Setting this on the cfg in memory before save
    # ensures the flag round-trips through TOML.
    cfg.pod.initialized = True
    cfg.save()
    print(tr("\nConfig saved to {path}").format(path=Config.path()))

    # Surface the auto-detected tuning profile so the user can see what
    # `winpodx setup` decided about their host (#215). The detection is
    # pure /proc reads; safe to call regardless of backend.
    from winpodx.utils.specs import (
        detect_tuning_capability,
        format_tuning_summary,
        recommend_tuning_profile,
    )

    cap = detect_tuning_capability(vm_cpu_cores=cfg.pod.cpu_cores, vm_ram_gb=cfg.pod.ram_gb)
    profile = recommend_tuning_profile(cap, user_pref=cfg.pod.tuning_profile)
    print(tr("\n[Tuning]"))
    print(format_tuning_summary(cap, profile))

    _ensure_oem_token_staged()

    # v0.2.0.2: stamp installed_version.txt so a follow-up `winpodx migrate`
    # doesn't misclassify this fresh install as a "pre-tracker upgrade from
    # 0.1.7". Migrate's pre-tracker fallback (config exists but no marker
    # → assume baseline 0.1.7) is only correct for actual upgrades from
    # before the marker existed; for fresh `--purge` reinstalls it produces
    # a bogus "0.1.7 -> X detected" run that re-applies all the migration
    # steps unnecessarily. Only write if absent so an actual upgrade flow
    # (where the user manually ran setup over an existing install) isn't
    # downgraded.
    from winpodx import __version__ as _winpodx_version

    marker_path = config_dir() / "installed_version.txt"
    if not marker_path.exists():
        try:
            marker_path.write_text(_winpodx_version + "\n", encoding="utf-8")
        except OSError as e:
            print(tr("  warning: could not stamp install marker ({error})").format(error=e))

    # v0.1.9: bundled profiles were removed. Desktop entries are now created
    # by `winpodx app refresh` (auto-fired on first pod boot via
    # provisioner.ensure_ready). Until the user's first launch, only the
    # winpodx GUI itself appears in the menu.
    _register_all_desktop_entries()

    # #767: re-surface any ignored --storage-path / --win-iso right before the
    # final banner so it doesn't scroll off. Already printed once at the
    # decision point; this repeat is the one that survives a long install log.
    for _warn in _deferred_ignore_warnings:
        _print_prominent_warning(_warn)

    print("\n" + "=" * 40)
    print(tr(" Setup Complete"))
    print("=" * 40)
    print(tr("  Backend:  {backend}").format(backend=cfg.pod.backend))
    print(tr("  User:     {user}").format(user=cfg.rdp.user))
    print(tr("  IP:       {ip}").format(ip=cfg.rdp.ip))
    print(tr("  Scale:    {scale}%").format(scale=cfg.rdp.scale))
    dpi_str = f"{cfg.rdp.dpi}%" if cfg.rdp.dpi > 0 else tr("auto")
    print(tr("  DPI:      {dpi}").format(dpi=dpi_str))
    if cfg.pod.backend in ("podman", "docker"):
        print(tr("  CPU:      {cores} cores").format(cores=cfg.pod.cpu_cores))
        print(tr("  RAM:      {ram_gb} GB").format(ram_gb=cfg.pod.ram_gb))
        compose_path = config_dir() / "compose.yaml"
        print(tr("  Compose:  {path}").format(path=compose_path))
    print()

    # Full-provision flow: a standalone `winpodx setup` should finish
    # like a complete install (wait for Windows first-boot + apply-fixes +
    # discover apps + reverse-open), not stop at "container created".
    #
    # 0.6.0 item B: the `--create-only` flag is gone. install.sh now runs
    # `winpodx setup ... && winpodx provision --verbose`: setup creates the
    # container and the dedicated `provision` command runs the chain once.
    # To avoid running the chain twice in that flow, install.sh exports
    # WINPODX_NO_PROVISION=1 so setup skips its own provision tail and leaves
    # it to the explicit `winpodx provision` call. A standalone `winpodx
    # setup` (no env var) still finishes the full flow. Non-container
    # backends short-circuit (the helper has nothing to do for the manual backend).
    import os

    skip_provision = os.environ.get("WINPODX_NO_PROVISION") == "1"
    if cfg.pod.backend not in ("podman", "docker") or skip_provision:
        print(tr("Apps are now in your application menu."))
        print(tr("Just click any app. WinPodX handles the rest automatically."))
        if cfg.pod.backend in ("podman", "docker") and skip_provision:
            print(
                tr(
                    "\nWindows is booting in the background. "
                    "Run `winpodx provision` to finish (wait-ready + apply-fixes "
                    "+ discovery + reverse-open), or just `winpodx app run desktop`."
                )
            )
    else:
        deferred = _run_full_provision(
            cfg, on_progress=on_progress, require_agent=getattr(args, "require_agent", False)
        )
        if deferred is not None:
            # String code, not 1: SetupWorker shows str(exc.code). An int would
            # surface as "1". Uncaught CLI prints this text and exits 1, no traceback.
            raise SystemExit(deferred)
        print(tr("\nSetup + provisioning complete. Launch with `winpodx app run desktop`."))


def _recreate_container(cfg: Config) -> None:
    """Stop existing container and start fresh with new compose config.

    Thin AppImage (#363 mitigation, 0.6.0 item A): every ``sp.run`` here
    passes ``env=host_env()`` so the host container runtime + the host
    helpers it spawns (``systemd-run`` / ``netavark`` / ``aardvark-dns``)
    load HOST libcrypto / libssl rather than the bundled ones still on
    the AppImage's ``LD_LIBRARY_PATH``. Outside an AppImage ``host_env()``
    returns None -> ``env=None`` -> inherit (unchanged behaviour). The
    ``shutil.which`` calls below find the host binaries directly because
    the Thin AppImage no longer bundles a container stack to shadow them.
    """
    import subprocess as sp

    from winpodx.core.pod.remote import runtime_env, stage_payload

    compose_path = config_dir() / "compose.yaml"
    backend = cfg.pod.backend
    env = runtime_env(cfg)

    compose_cmd: list[str] | None = None
    if backend == "podman":
        podman_compose = find_podman_compose()
        if podman_compose:
            # Absolute path when resolved off-PATH (e.g. Homebrew) -- a bare
            # "podman-compose" would fail to exec once this subprocess's own
            # (minimal) PATH is used (#765, #725).
            compose_cmd = [podman_compose]
        else:
            try:
                sp.run(
                    ["podman", "compose", "version"],
                    capture_output=True,
                    check=True,
                    env=env,
                )
                compose_cmd = ["podman", "compose"]
            except (FileNotFoundError, sp.CalledProcessError):
                pass
    elif backend == "docker":
        if shutil.which("docker-compose"):
            compose_cmd = ["docker-compose"]
        else:
            compose_cmd = ["docker", "compose"]

    if not compose_cmd:
        # No compose provider → the container is never created, and setup later
        # fails with the cryptic `no such container "winpodx-windows"` (#644).
        # Say so loudly + actionably instead of silently skipping. #753: this
        # used to just print + `return`, which the caller (handle_setup)
        # ignores -- `winpodx setup` exited 0 as if it had succeeded, and the
        # real failure only surfaced minutes later as a cryptic "no such
        # container" from `pod wait-ready`. Raise so the CLI exits nonzero and
        # install.sh's captured-output path (SETUP_OK=0) shows this message
        # instead of a false "installed" banner.
        if backend == "podman":
            msg = (
                "ERROR: no compose provider found. winpodx creates the Windows "
                "container via compose, but neither `podman-compose` nor the "
                "`podman compose` plugin is installed, so the container can't be "
                "created (this is what later surfaces as "
                "'no such container \"winpodx-windows\"', #644).\n"
                "  Install it, then re-run `winpodx setup`:\n"
                "    Debian/Ubuntu:  sudo apt install podman-compose\n"
                "    Fedora:         sudo dnf install podman-compose\n"
                "    openSUSE:       sudo zypper install podman-compose\n"
                "    (fallback:      pipx install podman-compose)\n"
                "  Homebrew installs (common on immutable distros like Bazzite) "
                "are auto-detected even off PATH; if you already installed it via "
                "`brew install podman-compose` and still see this, make sure "
                'brew\'s bin dir is on PATH (`eval "$(brew shellenv)"`).'
            )
            print(tr(msg))
            raise RuntimeError("no compose provider found for the podman backend")
        else:
            msg = (
                "ERROR: no compose provider found for the docker backend. Install "
                "Docker Compose (the `docker compose` plugin or `docker-compose`), "
                "then re-run `winpodx setup`."
            )
            print(tr(msg))
            raise RuntimeError("no compose provider found for the docker backend")

    print(tr("\nRecreating container with new settings..."))
    compose_timeout = _compose_timeout_secs()
    # compose down may fail on fresh setup when no container exists yet
    try:
        down = sp.run(
            [*compose_cmd, "down"],
            cwd=compose_path.parent,
            capture_output=True,
            text=True,
            timeout=compose_timeout,
            env=env,
        )
    except sp.TimeoutExpired as exc:
        raise _compose_timeout_error(
            exc,
            phase=tr("stopping the existing container (compose down)"),
            backend=backend,
        ) from None
    if down.returncode != 0 and down.stderr:
        stderr = down.stderr.strip()
        if stderr and "no such" not in stderr.lower():
            print(
                tr("  Warning: compose down returned {rc}: {stderr}").format(
                    rc=down.returncode, stderr=stderr
                )
            )
    # Remote pod: compose up reads /oem on the pod host; sync it first.
    stage_payload(cfg)
    timeout_text = _compose_timeout_text(compose_timeout)
    print(
        tr(
            "Running compose up -d (timeout {timeout}). "
            "First-time image pull can take 10+ minutes on slow connections."
        ).format(timeout=timeout_text)
    )
    # Keep capture_output for the existing non-zero-exit message contract;
    # the timeout diagnostic below reports the captured pull state instead
    # of letting subprocess.TimeoutExpired escape as a traceback (#903).
    try:
        result = sp.run(
            [*compose_cmd, "up", "-d"],
            cwd=compose_path.parent,
            capture_output=True,
            text=True,
            timeout=compose_timeout,
            env=env,
        )
    except sp.TimeoutExpired as exc:
        raise _compose_timeout_error(
            exc,
            phase=tr("starting the Windows container (compose up -d)"),
            backend=backend,
        ) from None
    if result.returncode == 0:
        print(tr("Container started."))
    else:
        msg = result.stderr.strip()
        print(tr("Failed to start container: {msg}").format(msg=msg))
        raise RuntimeError(f"Container start failed: {msg}")


def handle_rotate_password(args: argparse.Namespace) -> None:
    """Rotate the Windows RDP password through the shared core transaction."""
    from winpodx.core.pod import PodState, pod_status
    from winpodx.core.rotation import RotationError, rotate_password

    cfg = Config.load()

    if cfg.pod.backend not in ("podman", "docker"):
        print(tr("Password rotation is only supported for podman/docker backends."))
        raise SystemExit(1)

    status = pod_status(cfg)
    if status.state != PodState.RUNNING:
        print(tr("Container is not running. Start it first: winpodx pod start --wait"))
        raise SystemExit(1)

    new_password = _generate_password()

    print(tr("Changing Windows user password..."))
    try:
        rotated = rotate_password(cfg, new_password)
    except KeyboardInterrupt:
        print(tr("Password rotation interrupted; check pending rotation state before retrying."))
        raise
    except RotationError as e:
        print(tr("Password rotation is unresolved: {error}").format(error=e))
        raise SystemExit(1) from e

    if not rotated:
        print(tr("Failed to change Windows password. Is the container fully booted?"))
        raise SystemExit(1)

    print(tr("Password rotated successfully."))
    print(tr("New password saved to {path}").format(path=Config.path()))


def _register_all_desktop_entries() -> None:
    """Register all app definitions as .desktop entries."""
    from winpodx.core.app import list_available_apps
    from winpodx.desktop.entry import install_desktop_entry, install_desktop_shortcut
    from winpodx.desktop.icons import (
        install_gui_launcher_desktop,
        install_winpodx_icon,
        update_icon_cache,
    )

    install_winpodx_icon()
    # G7: install the GUI launcher .desktop so `winpodx setup` standalone
    # (pip, dev checkout, package install missing the entry) leaves the
    # GUI discoverable in the app menu. No-ops if a system copy exists.
    install_gui_launcher_desktop()
    # NB: tray autostart / pod auto-start are opt-in -- setup does NOT enable
    # them. Run `winpodx autostart on` (or the GUI checkbox) to have the pod
    # come up on login. Booting Windows every login is heavy, so it's an
    # explicit choice, never forced by install.

    apps = list_available_apps()
    for app_info in apps:
        install_desktop_entry(app_info)

    # #769: "Windows Desktop" launcher, independent of whether any apps have
    # been discovered yet -- always available so users aren't stuck needing a
    # terminal for `winpodx app run desktop`.
    install_desktop_shortcut()

    if apps:
        update_icon_cache()
        print(tr("Registered {count} apps in desktop environment.").format(count=len(apps)))
