# SPDX-License-Identifier: MIT
"""Structured logging configuration for winpodx."""

from __future__ import annotations

import errno
import logging
import logging.handlers
import os
import re
import stat

# Match repr(argv) arguments first so spaces and escaped quotes cannot leak.
_RDP_PASSWORD_RE = re.compile(r"""(?P<quote>['"])/p:(?:\\.|(?!\1)[^\\])*\1|/p:\S+""")


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding, opener=self._open_private)

    @staticmethod
    def _open_private(path: str, flags: int) -> int:
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            os.close(fd)
            raise
        return fd

    def secure_existing_backups(self) -> None:
        for index in range(1, self.backupCount + 1):
            path = f"{self.baseFilename}.{index}"
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ELOOP):
                    logging.getLogger(__name__).warning("Could not secure log backup %s: %s", path, exc)
                continue
            try:
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    os.fchmod(fd, 0o600)
            except OSError as exc:
                logging.getLogger(__name__).warning("Could not secure log backup %s: %s", path, exc)
            finally:
                os.close(fd)


def setup_logging(level: int | None = None, log_file: bool = True) -> None:
    """Configure logging with console and optional rotating file handler.

    When ``level`` is ``None`` (the default), the logger reads its
    starting level from ``Config.load().logging.level``. This lets the
    user pin a level via the GUI Terminal tab's dropdown or by hand-
    editing ``[logging] level`` in ``winpodx.toml`` and have all
    ``winpodx`` CLI / GUI invocations honour it. Explicit numeric
    ``level`` arguments still win (for tests or callers that want a
    fixed level regardless of user config).

    Config-load failures (corrupt TOML, permissions) fall back to INFO
    rather than crashing the logger setup — the install flow has to
    keep logging usable even when the user's config is broken.
    """
    if level is None:
        try:
            from winpodx.core.config import Config

            level = Config.load().logging.numeric_level()
        except Exception:  # noqa: BLE001 — logger init must never crash
            level = logging.INFO

    root = logging.getLogger("winpodx")
    if root.handlers:
        # Already configured — re-apply level so a runtime change
        # (GUI dropdown → cfg.save → setup_logging()) flows through
        # without needing a winpodx restart.
        root.setLevel(level)
        for handler in root.handlers:
            if isinstance(handler, logging.handlers.RotatingFileHandler):
                handler.setLevel(level)
        return

    root.setLevel(level)

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    pw_filter = PasswordFilter()

    # Console handler: stderr, WARNING+ by default.
    console = logging.StreamHandler()
    console.setLevel(logging.WARNING)
    console.setFormatter(fmt)
    console.addFilter(pw_filter)
    root.addHandler(console)

    if log_file:
        try:
            from winpodx.utils.paths import config_dir

            log_dir = config_dir()
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "winpodx.log"

            file_handler = _PrivateRotatingFileHandler(
                log_path,
                maxBytes=5_000_000,  # 5 MB
                backupCount=2,
                encoding="utf-8",
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(fmt)
            file_handler.addFilter(pw_filter)

            root.addHandler(file_handler)
            file_handler.secure_existing_backups()
        except OSError:
            pass  # Can't write log file, continue without it.


class PasswordFilter(logging.Filter):
    """Filter that masks password values in log output."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        record.msg = self._mask_value(msg)
        # Clear args so downstream handlers do not re-run sanitized % original_args.
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self._mask_value(record.exc_text)
        if record.stack_info:
            record.stack_info = self._mask_value(record.stack_info)
        return True

    @staticmethod
    def _mask_value(text: str) -> str:
        """Replace password-like values with ***."""
        text = _RDP_PASSWORD_RE.sub(lambda match: f"{match[1] or ''}/p:***{match[1] or ''}", text)
        return re.sub(
            r"(password|pass|passwd|secret|token)\s*[=:]\s*\S+",
            r"\1=***",
            text,
            flags=re.IGNORECASE,
        )
