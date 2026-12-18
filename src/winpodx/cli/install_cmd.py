# SPDX-License-Identifier: MIT
"""Dispatch for ``winpodx install`` — install progress + storage state (0.6.0 item G).

Note: this is ``winpodx install <sub>`` (the top-level group), which is
distinct from ``winpodx app install`` (install a desktop entry for an app).
No collision: they are registered at different levels of the argparse tree.

Handler bodies live in their canonical locations:
  - ``install-status`` / ``install-resume`` : ``winpodx.cli.pod_install_status``
    and ``winpodx.cli.pod_install_resume``
  - ``grow-disk`` / ``disk-usage`` : ``winpodx.cli.pod`` (shared with the
    deprecated ``pod grow-disk`` / ``pod disk-usage`` aliases)

Keeping bodies in their original modules minimises churn.  This file is a
thin dispatcher only.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime


def handle_install_group(args: argparse.Namespace) -> None:
    """Route ``winpodx install <subcommand>`` to the appropriate handler."""
    cmd = args.install_command
    if cmd == "status":
        from winpodx.cli.pod_install_status import handle as _handle_status

        sys.exit(_handle_status(args))
    elif cmd == "resume":
        from winpodx.cli.pod_install_resume import handle as _handle_resume

        sys.exit(_handle_resume(args))
    elif cmd == "grow-disk":
        from winpodx.cli import pod as _pod

        _pod._grow_disk(
            target_size=getattr(args, "size", None),
            increment=getattr(args, "increment", None),
            extend_only=getattr(args, "extend_only", False),
            assume_yes=getattr(args, "yes", False),
        )
    elif cmd == "disk-usage":
        from winpodx.cli import pod as _pod

        _pod._disk_usage()
    elif cmd == "compact-disk":
        from winpodx.core.config import Config
        from winpodx.core.disk import COMPACT_DISK_TIMEOUT, DiskError, compact_guest_disk
        from winpodx.core.i18n import tr

        def show_progress(seconds: int) -> None:
            print(tr("Windows ReTrim elapsed: {seconds}s").format(seconds=seconds), flush=True)

        def show_cached(timestamp: int) -> None:
            date = datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")
            print(tr("Using the Windows ReTrim result recorded at {date}.").format(date=date))

        try:
            completed = compact_guest_disk(
                Config.load(),
                timeout=args.timeout if args.timeout is not None else COMPACT_DISK_TIMEOUT,
                progress=show_progress,
                cached=show_cached,
            )
        except DiskError as exc:
            print(exc, file=sys.stderr)
            sys.exit(1)
        if not completed:
            print(
                tr(
                    "Windows ReTrim is still running. "
                    "Rerun `winpodx install compact-disk` to check."
                )
            )
            sys.exit(2)
        print(tr("Windows ReTrim completed. Virtual disk capacity is unchanged."))
    else:
        print(
            "Usage: winpodx install {status|resume|grow-disk|disk-usage|compact-disk}",
            file=sys.stderr,
        )
        sys.exit(1)
