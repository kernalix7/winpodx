# SPDX-License-Identifier: MIT
"""System tray icon using Qt (QSystemTrayIcon)."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from winpodx.core.i18n import tr

if TYPE_CHECKING:
    from PySide6.QtWidgets import QMenu

    from winpodx.core.app import AppInfo
    from winpodx.core.devices import HostDevice
    from winpodx.core.process import TrackedProcess

log = logging.getLogger(__name__)


_TRAY_LOCK_FH = None  # held for the lifetime of the tray process

_TRAY_ADMIN_HINTS = (
    "control-panel",
    "task-manager",
    "command-processor",
    "powershell",
    "system-",
    "configuration",
    "diagnostic",
    "administrative",
    "registry-editor",
    "event-viewer",
    "services",
    "odbc",
    "iscsi",
    "memory-diagnostic",
    "drive-optimizer",
    "disk-cleanup",
)

_TRAY_USER_WINDOWS_HINTS = (
    "calculator",
    "media-player",
    "microsoft-store",
    "notepad",
    "paint",
    "photos",
    "snipping-tool",
    "terminal",
)


def _tray_app_sort_key(app_info: AppInfo) -> tuple[int, str]:
    slug = app_info.name.lower()
    executable = (app_info.executable or "").replace("\\", "/").lower()

    if app_info.essential:
        tier = 0
    elif any(hint in slug for hint in _TRAY_ADMIN_HINTS):
        tier = 3
    elif any(hint in slug for hint in _TRAY_USER_WINDOWS_HINTS):
        tier = 1
    elif any(
        marker in executable
        for marker in ("/program files/", "/program files (x86)/", "/users/", "/windowsapps/")
    ):
        tier = 1
    else:
        tier = 2

    return (tier, app_info.full_name.casefold())


def _visible_tray_apps(apps: Iterable[AppInfo]) -> list[AppInfo]:
    return sorted((app for app in apps if not app.hidden), key=_tray_app_sort_key)


def _tray_launch_kwargs(app_info: AppInfo) -> dict[str, object]:
    return {
        "launch_uri": app_info.launch_uri or None,
        "wm_class_hint": app_info.wm_class_hint or None,
        "default_args": app_info.args or None,
        "app_icon": app_info.icon_path or None,
        "rdp_overrides": app_info.rdp_overrides or None,
    }


_UNSET_MENU_SIGNATURE = object()


class _TrayMenuState:
    """Last content signature successfully rendered into one tray submenu.

    Tray submenus are refreshed eagerly at startup, from ``aboutToShow`` and
    from the 30 s status timer. Rebuilding an unchanged ``QMenu`` (``clear()``
    + re-add) makes Qt emit ``LayoutUpdated`` for that submenu over
    ``com.canonical.dbusmenu``. GNOME's AppIndicator extension recreates the
    submenu item on every layout update, so the submenu collapses the moment
    it is opened (#909). Keep a signature of the rendered content and skip the
    rebuild when it did not change.
    """

    __slots__ = ("signature",)

    def __init__(self) -> None:
        self.signature: object = _UNSET_MENU_SIGNATURE

    def matches(self, signature: object) -> bool:
        return self.signature != _UNSET_MENU_SIGNATURE and self.signature == signature


def _apps_menu_signature(apps: Iterable[AppInfo]) -> tuple[object, ...]:
    """Identity of the rendered Launch App menu, including launch parameters.

    The label alone is not enough: an app can keep its display name while its
    launch URI, default arguments or per-app RDP overrides change. A retained
    QAction carries the launcher built from the *old* values, so those values
    must participate in the signature.
    """
    return tuple(
        (
            app_info.name,
            app_info.full_name,
            app_info.executable,
            app_info.launch_uri,
            app_info.wm_class_hint,
            app_info.args,
            app_info.icon_path,
            # App profiles validate overrides to scalar values.
            dict(app_info.rdp_overrides),
        )
        for app_info in apps
    )


def _sessions_menu_signature(sessions: Iterable[TrackedProcess]) -> tuple[str, ...]:
    """Semantic target of each Terminate Session entry.

    ``app_name`` is what ``kill_session`` targets; enumeration order is not
    meaningful and must not force a rebuild.
    """
    return tuple(sorted(session.app_name for session in sessions))


def _devices_menu_signature(
    usb: Iterable[HostDevice], assigned: set[str]
) -> tuple[tuple[str, str, bool], ...]:
    """USB bind identity + display label + checked state for each entry."""
    signature: list[tuple[str, str, bool]] = []
    for host in usb:
        dc = host.to_device_config()
        signature.append((dc.key, host.label or dc.did, dc.key in assigned))
    return tuple(signature)


def _only_device_checks_changed(
    previous: object, current: tuple[tuple[str, str, bool], ...]
) -> bool:
    if not isinstance(previous, tuple) or len(previous) != len(current):
        return False
    return all(
        isinstance(old, tuple) and len(old) == 3 and old[:2] == new[:2]
        for old, new in zip(previous, current)
    )


def _enable_native_menu_scrolling(menu: QMenu) -> None:
    from PySide6.QtWidgets import QProxyStyle, QStyle, QStyleHintReturn, QStyleOption, QWidget

    if menu.style().styleHint(QStyle.StyleHint.SH_Menu_Scrollable, None, menu):
        return

    class _ScrollableMenuStyle(QProxyStyle):
        def styleHint(
            self,
            hint: QStyle.StyleHint,
            option: QStyleOption | None = None,
            widget: QWidget | None = None,
            returnData: QStyleHintReturn | None = None,  # noqa: N803 - Qt override
        ) -> int:
            if hint == QStyle.StyleHint.SH_Menu_Scrollable:
                return 1
            return super().styleHint(hint, option, widget, returnData)

    current = menu.style()
    proxy = _ScrollableMenuStyle(current.objectName() or current.name())
    proxy.setParent(menu)
    menu.setStyle(proxy)


def _refresh_tray_apps_menu(
    apps_menu: QMenu,
    make_launcher: Callable[[AppInfo], Callable[[], None]],
    on_desktop: Callable[[], None],
    state: _TrayMenuState | None = None,
) -> bool:
    from PySide6.QtGui import QAction

    from winpodx.core.app import list_available_apps

    try:
        available_apps = _visible_tray_apps(list_available_apps())
        signature = _apps_menu_signature(available_apps)
    except Exception as e:  # noqa: BLE001 -- preserve the last good tray menu
        log.warning("tray app menu refresh failed: %s", e)
        return False

    if state is not None and state.matches(signature):
        return True

    _enable_native_menu_scrolling(apps_menu)
    apps_menu.clear()

    for app_info in available_apps:
        action = QAction(app_info.full_name, apps_menu)
        action.triggered.connect(make_launcher(app_info))
        apps_menu.addAction(action)

    if not available_apps:
        no_apps = QAction(tr("(no apps - run 'winpodx setup')"), apps_menu)
        no_apps.setEnabled(False)
        apps_menu.addAction(no_apps)

    apps_menu.addSeparator()
    desktop_action = QAction(tr("Full Desktop"), apps_menu)
    desktop_action.triggered.connect(on_desktop)
    apps_menu.addAction(desktop_action)
    if state is not None:
        state.signature = signature
    return True


def _refresh_sessions_menu(
    sessions_menu: QMenu,
    make_kill: Callable[[str], Callable[[], None]],
    state: _TrayMenuState | None = None,
) -> None:
    """Refresh the Terminate Session submenu only when its targets changed."""
    from PySide6.QtGui import QAction

    try:
        from winpodx.core.process import list_active_sessions

        active = list(list_active_sessions())
        signature = _sessions_menu_signature(active)
    except Exception as e:  # noqa: BLE001 — never crash the tray on enumeration
        log.warning("sessions menu: enumeration failed: %s", e)
        active = []
        signature = ()

    if state is not None and state.matches(signature):
        return

    sessions_menu.clear()
    # Parent each QAction to the submenu (#573). A parentless QAction added
    # via addAction() is kept on the *Python* side only; when this closure
    # returns, the local refs drop and PySide6 garbage-collects the actions,
    # so the submenu ends up empty — which DBusMenu/Plasma exports as a
    # submenu with ZERO children that can't be opened (confirmed via
    # `dbusmenu GetLayout`: Terminate/USB had no children while the eagerly
    # built Launch App / Maintenance submenus did). Giving the QAction a C++
    # parent (the menu) makes it outlive the closure.
    if not active:
        empty = QAction(tr("(no active sessions)"), sessions_menu)
        empty.setEnabled(False)
        sessions_menu.addAction(empty)
    else:
        for s in active:
            act = QAction(tr("Terminate: {name}").format(name=s.app_name), sessions_menu)
            act.triggered.connect(make_kill(s.app_name))
            sessions_menu.addAction(act)

    if state is not None:
        state.signature = signature


def _refresh_devices_menu(
    devices_menu: QMenu,
    make_toggle: Callable[[HostDevice], Callable[[bool], None]],
    state: _TrayMenuState | None = None,
) -> None:
    """Refresh the USB Devices submenu only when its content changed.

    A checked-state-only change updates the existing QActions in place rather
    than clearing them: rebuilding would emit another ``LayoutUpdated`` for a
    submenu that GNOME is already showing.
    """
    from PySide6.QtGui import QAction

    from winpodx.core import devices as D
    from winpodx.core.config import Config

    try:
        cfg = Config.load()
        assigned = {d.key for d in D.parse_entries(cfg.pod.devices) if d.dtype == "usb"}
        usb = list(D.list_host_usb())
        signature = _devices_menu_signature(usb, assigned)
    except Exception as e:  # noqa: BLE001 — never crash the tray on enumeration
        log.warning("device menu: enumeration failed: %s", e)
        usb = []
        signature = ()

    previous = state.signature if state is not None else _UNSET_MENU_SIGNATURE
    if not signature and previous == signature:
        return

    if state is not None and _only_device_checks_changed(previous, signature):
        actions = devices_menu.actions()
        if len(actions) == len(signature):
            for action, (_, _, checked) in zip(actions, signature):
                # A failed toggle can leave the UI out of sync even when the
                # persisted assignment did not change.
                if action.isChecked() != checked:
                    action.setChecked(checked)
            state.signature = signature
            return

    devices_menu.clear()
    # Parent QActions to the submenu so they survive this closure (#573) —
    # see _refresh_sessions_menu for the GC / empty-DBusMenu-children detail.
    if not usb:
        empty = QAction(tr("(no USB devices detected)"), devices_menu)
        empty.setEnabled(False)
        devices_menu.addAction(empty)
    else:
        for host, (_, label, checked) in zip(usb, signature):
            act = QAction(label, devices_menu)
            act.setCheckable(True)
            act.setChecked(checked)
            # `triggered` (not `toggled`) fires only on user clicks, so the
            # programmatic setChecked above doesn't kick off a spurious op.
            act.triggered.connect(make_toggle(host))
            devices_menu.addAction(act)

    if state is not None:
        state.signature = signature


def _acquire_tray_lock() -> bool:
    """Return True if we got the tray flock, False if another tray owns it.

    The lockfile lives under ``$XDG_RUNTIME_DIR/winpodx/`` (falls back to
    ``~/.config/winpodx/``); the file handle is kept on the module so
    the lock survives until the process exits. ``GUI`` calls
    ``_maybe_spawn_tray`` which already does a ``pgrep`` pre-check, so
    this lock is the second line of defence -- catches the case where
    pgrep is unavailable or the user manually runs `winpodx tray` while
    one is already up.
    """
    import fcntl
    import os
    from pathlib import Path

    global _TRAY_LOCK_FH
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime).is_dir():
        lock_dir = Path(runtime) / "winpodx"
    else:
        from winpodx.utils.paths import config_dir

        lock_dir = config_dir()
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "tray.lock"
    try:
        fh = open(lock_path, "w")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError):
        return False
    try:
        fh.truncate(0)
        fh.write(str(os.getpid()))
        fh.flush()
    except OSError:
        pass
    _TRAY_LOCK_FH = fh
    return True


def run_tray() -> None:
    """Launch the system tray icon application."""
    if not _acquire_tray_lock():
        log.info("WinPodX tray already running; exiting.")
        return

    try:
        from PySide6.QtCore import QObject, QTimer, Signal, Slot
        from PySide6.QtGui import QAction
        from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon
    except ImportError:
        from winpodx.utils.install_source import pyside6_install_hint

        print(pyside6_install_hint())
        sys.exit(1)

    import threading

    from winpodx.core import devices as D
    from winpodx.core.config import Config
    from winpodx.core.pod import PodState, pod_status, start_pod, stop_pod
    from winpodx.core.process import list_active_sessions
    from winpodx.core.provisioner import ensure_ready
    from winpodx.core.rdp import launch_app
    from winpodx.display.detector import display_info

    app = QApplication(sys.argv)
    app.setApplicationName("winpodx")
    # Bind to the installed desktop entry so Wayland compositors (KDE,
    # GNOME) resolve the app id -> correct icon + identity for the tray
    # item. Without this, KDE may render the StatusNotifierItem with a
    # generic/blank icon or quietly file it under the hidden overflow.
    app.setDesktopFileName("winpodx")
    app.setQuitOnLastWindowClosed(False)

    # Resolve the bundled SVG so the system-tray icon actually shows up.
    # Without ``tray.setIcon`` Qt logs ``QSystemTrayIcon::setVisible: No
    # Icon set`` and most DEs (KDE Plasma, GNOME extensions) just don't
    # render the indicator at all.
    from PySide6.QtGui import QIcon

    from winpodx.desktop.icons import bundled_data_path

    icon_path = bundled_data_path("winpodx-icon.svg")
    tray_icon = QIcon(str(icon_path)) if icon_path is not None else QIcon.fromTheme("computer")
    app.setWindowIcon(tray_icon)

    tray = QSystemTrayIcon()
    tray.setIcon(tray_icon)
    tray.setToolTip(tr("WinPodX - Windows App Integration"))

    menu = QMenu()

    # Quit coordination. ``closing`` is set once the user confirms Quit: it
    # stops new work from being queued, aborts launches that are still in
    # readiness, and suppresses notifications from landing in a dying tray.
    # Every finite background task is tracked so the shutdown path can join
    # them before the final pod stop -- otherwise a launch that is mid-way
    # through ensure_ready() could start (or restart) the pod *after* Quit
    # already stopped it, leaving a container running with no tray and no UI.
    closing = threading.Event()
    idle_stop = threading.Event()
    launch_lock = threading.Lock()
    workers_lock = threading.RLock()
    worker_threads: list[threading.Thread] = []

    def _start_worker(target: Callable[[], None], name: str = "winpodx-tray-worker") -> None:
        # Registration and start() happen under the lock so the shutdown
        # thread can never observe a registered-but-not-yet-started thread
        # (join() on that raises RuntimeError) and never misses one that
        # raced past the ``closing`` check. The lock is reentrant because a
        # slot delivered synchronously on this thread can start another
        # worker while the lock is already held.
        with workers_lock:
            if closing.is_set():
                return
            worker_threads[:] = [worker for worker in worker_threads if worker.is_alive()]
            worker = threading.Thread(target=target, name=name, daemon=True)
            worker_threads.append(worker)
            worker.start()

    dashboard_action = QAction(tr("Open Dashboard"), menu)
    menu.addAction(dashboard_action)
    menu.addSeparator()

    status_action = QAction(tr("Status: checking..."), menu)
    status_action.setEnabled(False)
    menu.addAction(status_action)

    sessions_action = QAction(tr("Sessions: 0"), menu)
    sessions_action.setEnabled(False)
    menu.addAction(sessions_action)

    menu.addSeparator()

    start_action = QAction(tr("Start Pod"), menu)
    stop_action = QAction(tr("Stop Pod"), menu)
    restart_action = QAction(tr("Restart Pod"), menu)

    def _open_dashboard() -> None:
        """Launch the main GUI window as a detached subprocess.

        Single-process GUI + tray would be ideal but the GUI's
        QApplication lifecycle clashes with the tray's
        ``setQuitOnLastWindowClosed(False)``. Spawning is the cleanest
        win until we unify the two into one process.
        """
        import os
        import shutil as _shutil
        import subprocess as _sp

        cmd = _shutil.which("winpodx") or sys.executable
        args = [cmd, "gui"] if cmd != sys.executable else [cmd, "-m", "winpodx", "gui"]
        try:
            _sp.Popen(
                args,
                stdin=_sp.DEVNULL,
                stdout=_sp.DEVNULL,
                stderr=_sp.DEVNULL,
                start_new_session=True,
                close_fds=True,
                env=os.environ.copy(),
            )
        except OSError as e:
            tray.showMessage(
                "WinPodX",
                tr("Could not open dashboard: {e}").format(e=e),
                QSystemTrayIcon.MessageIcon.Warning,
            )

    dashboard_action.triggered.connect(_open_dashboard)

    # Cache the previous state across refresh ticks so the tray can drive
    # state-transition behaviour — currently the RUNNING → UNRESPONSIVE
    # auto-recovery flow + its notifications. Holds the PodState value of
    # the most recent eligible observation, or None at startup / when deferred.
    state_cache: dict[str, object] = {"prev": None, "recovery_inflight": False}

    def _trigger_unresponsive_recovery(cfg: Config) -> None:
        """Run the agent-side TermService cycle in a background thread.

        The tray's status timer keeps polling while this runs. The
        recovery itself takes up to ~30 s (TermService stop + start +
        RDP re-probe window), so it must not block the UI thread.
        Re-entry is guarded via ``state_cache['recovery_inflight']`` so
        a flapping pod doesn't pile up overlapping recovery threads.
        """
        from winpodx.core.pod.recovery import RecoveryAction, try_recover_rdp
        from winpodx.desktop.notify import (
            notify_pod_needs_manual_restart,
            notify_pod_recovered,
        )
        from winpodx.desktop.tray_spawn import _install_in_progress

        if state_cache["recovery_inflight"]:
            return
        state_cache["recovery_inflight"] = True

        def worker() -> None:
            try:
                result = try_recover_rdp(cfg)
            except Exception as e:  # noqa: BLE001 — must not crash the tray
                log.warning("Recovery worker crashed: %s", e)
                if _install_in_progress():
                    state_cache["prev"] = None
                else:
                    notify_pod_needs_manual_restart(f"recovery worker error: {e}")
            else:
                if _install_in_progress():
                    state_cache["prev"] = None
                    return
                if result.success:
                    notify_pod_recovered()
                    return

                detail = ""
                if result.action == RecoveryAction.AGENT_UNREACHABLE:
                    detail = "agent unreachable"
                elif result.action == RecoveryAction.RDP_STILL_DOWN:
                    detail = "RDP still down after TermService restart"
                if result.detail:
                    detail = f"{detail} — {result.detail}" if detail else result.detail
                notify_pod_needs_manual_restart(detail)
            finally:
                state_cache["recovery_inflight"] = False

        _start_worker(worker, "winpodx-pod-recovery")

    def refresh_status() -> None:
        if closing.is_set():
            return
        cfg = Config.load()
        try:
            s = pod_status(cfg)
            state_text = s.state.value
            if s.state == PodState.RUNNING:
                state_text += f" ({s.ip})"
            status_action.setText(tr("Pod: {state}").format(state=state_text))
            start_action.setEnabled(s.state == PodState.STOPPED)
            stop_action.setEnabled(s.state == PodState.RUNNING)
            restart_action.setEnabled(s.state in (PodState.RUNNING, PodState.UNRESPONSIVE))

            # State-transition behaviour: RUNNING → UNRESPONSIVE fires the
            # auto-recovery flow + a "trying to wake the guest"
            # notification. Recovery worker emits either
            # `notify_pod_recovered` or `notify_pod_needs_manual_restart`
            # when it completes, so we don't need to drive those here.
            prev = state_cache["prev"]
            if s.state == PodState.UNRESPONSIVE:
                # Suppress UNRESPONSIVE-driven recovery during shell or GUI
                # installation. [3/4] "Waiting for Windows activation" and
                # [4/4] "Waiting for OEM reboot pass" both legitimately
                # have RDP down for several minutes while Windows is in
                # Sysprep or rebooting -- firing TermService restart
                # against a guest that's still on its first boot loops
                # the install path and shows the user spurious
                # "Pod stopped responding" notifications.
                from winpodx.desktop.tray_spawn import _install_in_progress

                if _install_in_progress():
                    state_cache["prev"] = None
                elif not state_cache["recovery_inflight"]:
                    state_cache["prev"] = s.state
                    if prev != PodState.UNRESPONSIVE:
                        from winpodx.desktop.notify import notify_pod_unresponsive

                        notify_pod_unresponsive(s.ip or cfg.rdp.ip)
                        _trigger_unresponsive_recovery(cfg)
            else:
                state_cache["prev"] = s.state
        except Exception as e:
            log.warning("Failed to get pod status: %s", e)
            status_action.setText(tr("Pod: error"))

        # Must not raise: refresh_status is a QTimer slot (30s tick) -- an
        # uncaught exception propagates out of the Qt event loop and aborts
        # app.exec(), so the tray icon appears at launch then silently vanishes
        # on the first tick. list_active_sessions() globs + reads + os.kill()s
        # and can raise OSError, so guard it (mirrors _rebuild_sessions_menu).
        try:
            active = list_active_sessions()
        except Exception as e:  # noqa: BLE001 -- never crash the tray event loop
            log.warning("Failed to list active sessions: %s", e)
            active = []
        sessions_action.setText(tr("Sessions: {n}").format(n=len(active)))

        # Keep the Terminate-Session / USB-Devices submenus fresh from the timer
        # tick (#573). KDE/Plasma's StatusNotifierItem renders the tray menu over
        # DBusMenu, which does NOT reliably deliver a *nested* submenu's
        # aboutToShow — so the two submenus (populated only via their own
        # aboutToShow) stayed stuck at their build-time content ("(no active
        # sessions)" / "(no USB devices detected)") and looked broken even though
        # the top-level "Sessions: N" count (refreshed here) was correct.
        # Rebuilding them on this always-firing QTimer tick keeps them current
        # regardless of whether aboutToShow fires. Guarded: this is a QTimer slot
        # and must never raise (an uncaught exception aborts app.exec()).
        for _rebuild in (_rebuild_apps_menu, _rebuild_sessions_menu, _rebuild_devices_menu):
            try:
                _rebuild()
            except Exception as e:  # noqa: BLE001 -- never crash the tray event loop
                log.warning("tray submenu refresh failed: %s", e)

        # Re-assert the icon every tick. KDE/GNOME StatusNotifier hosts can
        # restart (plasmashell reload, panel reconfigure, host crash) and Qt
        # does NOT reliably re-register the item afterwards -> the icon
        # vanishes and never comes back ("트레이가 자꾸 사라진다"). show() is a
        # no-op when the item is already registered and RE-registers it when
        # the host has come back, so re-asserting on every 30s tick keeps the
        # icon alive across host restarts. The startup _ensure_tray_visible
        # retry only covers the first appearance, not later host cycles.
        try:
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.show()
        except Exception as e:  # noqa: BLE001 -- never crash the tray event loop
            log.debug("tray re-assert failed: %s", e)

    class _TraySignals(QObject):
        """GUI-thread receiver for results produced by tray worker threads.

        Widgets may only be touched from the thread that owns them, and
        ``QTimer.singleShot`` created inside a worker is not a reliable hop
        back to the GUI thread. Signals emitted on a QObject whose affinity is
        the GUI thread are delivered through a queued connection, so these
        slots run inside ``app.exec()`` on the main thread.
        """

        message = Signal(str, str, bool)
        refresh = Signal()
        quit_requested = Signal()

        @Slot(str, str, bool)
        def show_message(self, title: str, detail: str, failed: bool) -> None:
            if closing.is_set():
                return
            icon = (
                QSystemTrayIcon.MessageIcon.Critical
                if failed
                else QSystemTrayIcon.MessageIcon.Information
            )
            tray.showMessage(title, detail, icon)

        @Slot()
        def refresh_status(self) -> None:
            refresh_status()

        @Slot()
        def quit_app(self) -> None:
            app.quit()

    # Parented to the tray icon so the receiver cannot be garbage-collected
    # while app.exec() is running (the #573 lesson), which would silently drop
    # the queued deliveries.
    worker_signals = _TraySignals(tray)
    worker_signals.message.connect(worker_signals.show_message)
    worker_signals.refresh.connect(worker_signals.refresh_status)
    worker_signals.quit_requested.connect(worker_signals.quit_app)

    def _run_in_thread(fn: Callable[[], object], success_msg: str, error_msg: str) -> None:
        """Run a pod operation off the GUI thread and report the outcome."""

        def wrapper() -> None:
            try:
                result = fn()
                detail = getattr(result, "error", "")
                if detail:
                    # Durable trace: the toast is transient and Quit removes
                    # it, so the failure must also reach winpodx.log (#901).
                    log.warning("tray background operation failed: %s", detail)
                    worker_signals.message.emit(
                        "WinPodX",
                        tr("{msg}: {detail}").format(msg=error_msg, detail=detail),
                        True,
                    )
                else:
                    worker_signals.message.emit("WinPodX", success_msg, False)
            except Exception as e:  # noqa: BLE001 -- never escape a tray worker
                log.warning("tray background operation failed: %s", e)
                worker_signals.message.emit(
                    "WinPodX Error",
                    tr("{msg}: {detail}").format(msg=error_msg, detail=e),
                    True,
                )
            worker_signals.refresh.emit()

        _start_worker(wrapper, "winpodx-tray-op")

    def on_start() -> None:
        cfg = Config.load()
        _run_in_thread(lambda: start_pod(cfg), tr("Pod started"), tr("Failed to start pod"))

    def on_stop() -> None:
        cfg = Config.load()
        _run_in_thread(lambda: stop_pod(cfg), tr("Pod stopped"), tr("Failed to stop pod"))

    def on_restart() -> None:
        cfg = Config.load()

        def _restart():
            stop_pod(cfg)
            return start_pod(cfg)

        _run_in_thread(_restart, tr("Pod restarted"), tr("Failed to restart pod"))

    start_action.triggered.connect(on_start)
    stop_action.triggered.connect(on_stop)
    restart_action.triggered.connect(on_restart)

    menu.addAction(start_action)
    menu.addAction(stop_action)
    menu.addAction(restart_action)

    menu.addSeparator()

    apps_menu = QMenu(tr("Launch App"))
    apps_menu_state = _TrayMenuState()

    def _launch_from_tray(app_info: AppInfo | None = None) -> None:
        """Launch through the readiness preflight, off the GUI thread (#901).

        Matches `winpodx app run`: start/wait for the pod, repair RDP, then
        hand the *returned* config to ``launch_app``. Per-app overrides are
        forwarded unchanged.
        """

        def launch() -> None:
            # Readiness rotates the guest password and may start the pod, so
            # overlapping tray clicks must not interleave.
            with launch_lock:
                if closing.is_set():
                    return
                cfg = ensure_ready(Config.load())
                # Readiness can take minutes. If Quit was confirmed while it
                # ran, the shutdown path is about to stop the pod again --
                # spawning FreeRDP now would either fail against the stopping
                # pod or hand the user a window that dies on quit.
                if closing.is_set():
                    return
                if app_info is None:
                    launch_app(cfg)
                else:
                    launch_app(cfg, app_info.executable, **_tray_launch_kwargs(app_info))

        if app_info is None:
            success_msg = tr("Opening desktop...")
        else:
            success_msg = tr("Launching {name}...").format(name=app_info.full_name)
        _run_in_thread(launch, success_msg, tr("Launch failed"))

    def make_launcher(app_info: AppInfo) -> Callable[[], None]:
        return lambda: _launch_from_tray(app_info)

    def on_desktop() -> None:
        _launch_from_tray()

    def _rebuild_apps_menu() -> None:
        _refresh_tray_apps_menu(apps_menu, make_launcher, on_desktop, apps_menu_state)

    # Discovery, Hide/Show, installs and removals can change the app set while
    # the long-lived tray is running. Refresh immediately before it is opened.
    apps_menu.aboutToShow.connect(_rebuild_apps_menu)
    _rebuild_apps_menu()

    menu.addMenu(apps_menu)

    # Terminate-session submenu (#450): lists the tracked .cproc RDP sessions;
    # each entry SIGTERMs that session via core.process.kill_session — the same
    # path as `winpodx app kill`. Refreshed on open so it reflects live
    # sessions; unchanged targets keep the existing actions (#909).
    sessions_menu = QMenu(tr("Terminate Session"))
    sessions_menu_state = _TrayMenuState()

    def _make_session_kill(app_name: str):
        def handler() -> None:
            from winpodx.core.process import kill_session

            def op() -> None:
                if not kill_session(app_name):
                    raise RuntimeError("session not found or already closed")

            _run_in_thread(
                op,
                tr("Terminated session: {name}").format(name=app_name),
                tr("Failed to terminate {name}").format(name=app_name),
            )

        return handler

    def _rebuild_sessions_menu() -> None:
        _refresh_sessions_menu(sessions_menu, _make_session_kill, sessions_menu_state)

    # Refresh on open via aboutToShow so the list is current the instant the
    # user opens it — without this the submenu only refreshed on the 30 s timer
    # tick, so a session started after launch took up to ~30 s to appear (#573
    # follow-up; reporter saw ~10-12 s). The earlier worry that aboutToShow
    # broke opening under Plasma was a misdiagnosis — the real cause was the
    # parentless-QAction GC fixed above; with the actions parented, aboutToShow
    # is safe. The helper only clears the submenu when the semantic session set
    # changes, so an unchanged refresh emits no LayoutUpdated (#909). The timer
    # rebuild stays as a fallback for hosts that don't deliver the nested
    # aboutToShow.
    sessions_menu.aboutToShow.connect(_rebuild_sessions_menu)
    _rebuild_sessions_menu()
    menu.addMenu(sessions_menu)

    menu.addSeparator()

    # USB device switcher (#300). A checkable entry per host USB device:
    # checked == redirected to the Windows guest. Toggling runs the
    # persist + live attach/detach off the UI thread (live op can take a
    # few seconds and may pop a pkexec prompt). The submenu is refreshed on
    # every open so it tracks hot-plugged devices + the current assignment;
    # unchanged content is left alone and a checked-only change updates the
    # existing actions in place (#909).
    devices_menu = QMenu(tr("USB Devices"))
    devices_menu_state = _TrayMenuState()

    def _make_device_toggle(host: D.HostDevice):
        dc = host.to_device_config()
        label = host.label or dc.did

        def handler(checked: bool) -> None:
            cfg = Config.load()

            def op() -> None:
                try:
                    running = pod_status(cfg).state == PodState.RUNNING
                except Exception:  # noqa: BLE001 — treat unknown state as not-running
                    running = False
                if checked:
                    D.assign_device(cfg, dc)
                    if running:
                        D.live_attach(cfg.pod.backend, cfg.pod.container_name, dc, cfg=cfg)
                else:
                    D.unassign_device(cfg, dc)
                    if running:
                        D.live_detach(cfg.pod.backend, cfg.pod.container_name, dc)

            if checked:
                _run_in_thread(
                    op,
                    tr("Attached {name} to the guest").format(name=label),
                    tr("Failed to attach {name}").format(name=label),
                )
            else:
                _run_in_thread(
                    op,
                    tr("Released {name} back to the host").format(name=label),
                    tr("Failed to detach {name}").format(name=label),
                )

        return handler

    def _rebuild_devices_menu() -> None:
        _refresh_devices_menu(devices_menu, _make_device_toggle, devices_menu_state)

    # Refresh on open (parented actions make aboutToShow safe) + timer fallback,
    # so hot-plugged USB devices show without waiting for the next tick — see the
    # Terminate-Session submenu above (#573 follow-up).
    devices_menu.aboutToShow.connect(_rebuild_devices_menu)
    _rebuild_devices_menu()
    menu.addMenu(devices_menu)

    menu.addSeparator()

    info = display_info()
    info_action = QAction(
        tr("Display: {session} / {de}").format(
            session=info["session_type"], de=info["desktop_environment"]
        ),
        menu,
    )
    info_action.setEnabled(False)
    menu.addAction(info_action)

    menu.addSeparator()

    maint_menu = QMenu(tr("Maintenance"))

    cleanup_action = QAction(tr("Clean Lock Files"), maint_menu)

    def on_cleanup() -> None:
        from winpodx.core.daemon import cleanup_lock_files

        removed = cleanup_lock_files()
        msg = (
            tr("Removed {n} lock files").format(n=len(removed))
            if removed
            else tr("No lock files found")
        )
        tray.showMessage("WinPodX", msg, QSystemTrayIcon.MessageIcon.Information)

    cleanup_action.triggered.connect(on_cleanup)
    maint_menu.addAction(cleanup_action)

    timesync_action = QAction(tr("Sync Windows Time"), maint_menu)

    def on_timesync() -> None:
        from winpodx.core.daemon import sync_windows_time

        ok = sync_windows_time(Config.load())
        msg = tr("Time synced") if ok else tr("Time sync failed")
        tray.showMessage("WinPodX", msg, QSystemTrayIcon.MessageIcon.Information)

    timesync_action.triggered.connect(on_timesync)
    maint_menu.addAction(timesync_action)

    suspend_action = QAction(tr("Suspend Pod"), maint_menu)

    def on_suspend() -> None:
        from winpodx.core.daemon import suspend_pod

        suspend_pod(Config.load())
        tray.showMessage("WinPodX", tr("Pod suspended"), QSystemTrayIcon.MessageIcon.Information)
        refresh_status()

    suspend_action.triggered.connect(on_suspend)
    maint_menu.addAction(suspend_action)

    menu.addMenu(maint_menu)

    menu.addSeparator()

    quit_action = QAction(tr("Quit WinPodX"), menu)

    def _finish_quit() -> None:
        """Tear down GUI + pod after every pending readiness task has settled.

        Runs on its own thread: a launch that is inside ``ensure_ready()`` can
        be waiting on a pod start or password rotation for minutes, and the
        tray must stay responsive while it drains (the menu is disabled
        instead of freezing the icon). Joining first is what makes the final
        stop final -- ``ensure_ready()`` starts the pod, so stopping before it
        returns would let readiness recreate the container after Quit (#901).
        """
        with workers_lock:
            pending = list(worker_threads)
        if pending:
            log.info("tray quit: waiting for %d background task(s) to settle", len(pending))
        for worker in pending:
            worker.join()

        # 1. Stop the Windows pod (best-effort -- a running session
        #    survives a tray-quit only if the user explicitly chose to,
        #    which is what the confirmation is for).
        try:
            stop_pod(Config.load())
        except Exception as e:  # noqa: BLE001
            log.debug("stop_pod during tray-quit failed: %s", e)

        # 2. Stop the reverse-open listener deliberately (#691). Until now it
        #    only died here as COLLATERAL of the pkill below -- the listener is
        #    a double-forked daemon so /proc/<pid>/cmdline is inherited from
        #    whoever spawned it: started from the GUI settings panel it matches
        #    "python.*winpodx.*gui" and got killed; started from `pod start` /
        #    provision it didn't. Make the stop explicit + deterministic.
        try:
            from winpodx.reverse_open.lifecycle import stop_listener

            stop_listener()
        except Exception as e:  # noqa: BLE001
            log.debug("stop_listener during tray-quit failed: %s", e)

        # 3. Close any winpodx GUI / dashboard process the user may
        #    have open. Three launcher cmdline shapes exist:
        #      (a) install.sh wrapper:  python -m winpodx gui
        #      (b) pip / venv entry pt: python /.../venv/bin/winpodx gui
        #      (c) source path-style:   python /.../src/winpodx/__main__.py gui
        #    A "python ... winpodx ... gui" pattern catches all three.
        #    Earlier we tried to anchor to ``-m winpodx gui`` only --
        #    that missed the venv entry-point shape and Quit silently
        #    no-op'd against a tray running under dev install. Quit is
        #    an explicit user click, so over-killing (the worst case is
        #    a stray pytest run that happens to have ``winpodx`` and
        #    ``gui`` in argv) is the safer failure mode.
        try:
            import subprocess as _sp

            _sp.run(
                ["pkill", "-f", r"python.*winpodx.*gui"],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, _sp.TimeoutExpired):
            pass

        # 4. Quit the tray itself -- marshalled onto the GUI thread, since
        #    QApplication.quit() must not be called from this worker.
        worker_signals.quit_requested.emit()

    def _confirmed_quit() -> None:
        """Ask, then hand the teardown to ``_finish_quit``.

        User asked the tray Quit to be a real exit -- stop the Windows
        pod, close any dashboard window the user may have open, then
        exit the tray itself. A QMessageBox confirms first so a stray
        click doesn't cycle the pod (~30s recreate cost + RDP session
        loss).
        """
        from PySide6.QtWidgets import QMessageBox

        if closing.is_set():
            return
        reply = QMessageBox.question(
            None,
            "WinPodX",
            tr(
                "Quit WinPodX completely?\n\nThis stops the Windows container "
                "and closes any open dashboard window."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # From here on the tray is one-way: no new background work, no late
        # notifications, no restarts from a readiness that is still running.
        closing.set()
        idle_stop.set()
        timer.stop()
        tray_retry_timer.stop()
        menu.setEnabled(False)
        threading.Thread(target=_finish_quit, name="winpodx-tray-shutdown", daemon=False).start()

    quit_action.triggered.connect(_confirmed_quit)
    menu.addAction(quit_action)

    tray.setContextMenu(menu)
    tray.show()

    # Some DEs (KDE Plasma, GNOME + AppIndicator) register their
    # StatusNotifier host a few seconds AFTER login -- and the autostart
    # .desktop launches ``winpodx tray`` early, so the very first show()
    # can land before any tray host exists. Qt does not retry on its own,
    # so the icon silently never appears ("트레이가 안뜰 때가 있어").
    # Re-show() on a bounded timer until a host shows up; genuinely
    # tray-less sessions (e.g. stock GNOME) just exhaust the retries and
    # fall back to the dashboard.
    tray_retry = {"left": 30}  # ~60 s at a 2 s cadence

    def _ensure_tray_visible() -> None:
        # QTimer slot: must not raise, or the exception aborts the event loop
        # and kills the tray we're trying to keep alive.
        try:
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.show()  # re-register with the now-present host
                tray_retry_timer.stop()
                log.info("system-tray host appeared; tray icon shown.")
                return
            tray_retry["left"] -= 1
            if tray_retry["left"] <= 0:
                tray_retry_timer.stop()
                log.warning(
                    "no system-tray host after 60 s; this DE may lack a tray "
                    "(stock GNOME needs the AppIndicator extension). Use "
                    "`winpodx gui` for the dashboard instead."
                )
        except Exception as e:  # noqa: BLE001 -- never crash the tray event loop
            log.warning("tray visibility retry failed: %s", e)
            tray_retry_timer.stop()

    tray_retry_timer = QTimer()
    tray_retry_timer.timeout.connect(_ensure_tray_visible)
    if not QSystemTrayIcon.isSystemTrayAvailable():
        log.info("no system-tray host yet; will retry show() for up to 60 s.")
        tray_retry_timer.start(2000)

    refresh_status()

    timer = QTimer()
    timer.timeout.connect(refresh_status)
    timer.start(30000)

    # Auto-start the pod on tray launch (i.e. on login / reboot, since the
    # autostart .desktop runs `winpodx tray`). Gated on cfg.pod.auto_start
    # (default on). Runs on a background thread so the icon appears
    # immediately; resumes a suspended pod, otherwise cold-starts it, and is
    # a no-op when it's already running. Best-effort -- a failure just leaves
    # the pod stopped and is logged, never crashes the tray.
    def _autostart_pod() -> None:
        try:
            c = Config.load()
            if not getattr(c.pod, "auto_start", True):
                return
            if c.pod.backend not in ("podman", "docker"):
                return
            if pod_status(c).state == PodState.RUNNING:
                return
            from winpodx.core.daemon import is_pod_paused, resume_pod

            if is_pod_paused(c):
                log.info("auto-start: resuming suspended pod on tray launch")
                resume_pod(c)
            else:
                log.info("auto-start: starting pod on tray launch")
                start_pod(c)
        except Exception as e:  # noqa: BLE001 -- never crash the tray
            log.warning("auto-start failed: %s", e)

    _start_worker(_autostart_pod, "winpodx-pod-autostart")

    # systemd-logind PrepareForSleep listener (issue #TBD). On host
    # resume the QEMU guest sees a wall-clock jump and its RDP TCP
    # listener goes stale -- the user sees the tray frozen on
    # "starting" because the existing UNRESPONSIVE classifier can take
    # several poll cycles to fire. Subscribing to the system bus lets
    # us trigger recovery in seconds instead of minutes.
    def _on_prepare_for_sleep(active: bool) -> None:
        if active:
            # Pre-sleep -- nothing to do here yet (future: pause container).
            log.debug("PrepareForSleep(active=True): host suspending")
            return
        # Post-resume. Give the network stack a few seconds to come back
        # up, then refresh + trigger recovery if RDP is now stale.
        log.info("PrepareForSleep(active=False): host resumed, refreshing pod state")
        QTimer.singleShot(5000, refresh_status)

    try:
        from PySide6.QtCore import SLOT
        from PySide6.QtDBus import QDBusConnection

        # PySide6's QDBusConnection.connect has NO overload taking a bare
        # Python callable -- every shape ends in (receiver: QObject,
        # slot: SLOT("name(sig)")). Passing the plain function raised
        # ``called with wrong argument types: connect(str,str,str,str,str,
        # function)`` on every PySide6, so the subscription NEVER succeeded
        # and fast suspend/resume recovery silently fell back to the 30 s
        # poll since it shipped (#690).
        class _SleepListener(QObject):
            @Slot(bool)
            def onPrepareForSleep(self, active: bool) -> None:
                _on_prepare_for_sleep(active)

        bus = QDBusConnection.systemBus()
        if bus.isConnected():
            # Keep a durable reference by hanging the receiver off the tray
            # icon: a local-only QObject can be GC'd out from under the D-Bus
            # connection (the #573 lesson), killing the subscription again.
            tray._winpodx_sleep_listener = _SleepListener()
            ok = bus.connect(
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "PrepareForSleep",
                "b",
                tray._winpodx_sleep_listener,
                SLOT("onPrepareForSleep(bool)"),
            )
            if not ok:
                log.debug(
                    "QDBus PrepareForSleep subscription failed; "
                    "host-suspend recovery will rely on the 30 s poll instead."
                )
        else:
            log.debug("system D-Bus not connected; skipping PrepareForSleep subscription")
    except ImportError:
        # PySide6.QtDBus not available in some packaging variants. The
        # 30 s status poll still catches resume eventually -- D-Bus is
        # the fast path, not the only path.
        log.debug("PySide6.QtDBus not available; skipping sleep listener")
    except TypeError as e:
        # Defensive: if a future PySide6 changes the overload shape again,
        # log + degrade to the 30 s poll instead of crashing the tray.
        log.warning(
            "QDBus PrepareForSleep subscribe failed (%s); tray will rely on the 30 s poll.",
            e,
        )

    cfg = Config.load()

    # Reverse-open listener self-heal at tray startup (#691). The listener was
    # only (re)started by `pod start` and the app-launch ensure_ready path --
    # starting just the GUI/tray left it dead even with reverse_open.enabled,
    # so Windows->Linux "Open with" silently no-op'd until the next app launch.
    # ensure_listener_running is idempotent + gated on cfg.reverse_open.enabled;
    # run it off the UI thread (it forks + waits for a ready sentinel).
    def _ensure_reverse_open_listener() -> None:
        try:
            from winpodx.cli.host_open import ensure_listener_running

            ensure_listener_running(cfg)
        except Exception as e:  # noqa: BLE001 -- never block/crash tray startup
            log.debug("reverse-open listener ensure at tray start failed: %s", e)

    _start_worker(_ensure_reverse_open_listener, "winpodx-reverse-open-ensure")

    if cfg.pod.idle_timeout > 0:
        from winpodx.core.daemon import run_idle_monitor

        threading.Thread(
            target=run_idle_monitor,
            args=(cfg, idle_stop),
            daemon=True,
        ).start()

    # Periodic checksum-gated icon refresh (runs regardless of idle timeout):
    # picks up a Windows app update's new icon without a manual Refresh.
    from winpodx.core.daemon import run_icon_refresh_monitor

    threading.Thread(
        target=run_icon_refresh_monitor,
        args=(cfg, idle_stop),
        daemon=True,
    ).start()

    # Session window-reaper (#680): reap RAIL sessions whose windows have closed.
    # The per-launch reaper dies with the short-lived `winpodx app run` process,
    # so the tray (long-lived) is the reliable host. Always on; no-op without
    # wmctrl.
    from winpodx.core.daemon import run_session_window_reaper

    threading.Thread(
        target=run_session_window_reaper,
        args=(cfg, idle_stop),
        daemon=True,
    ).start()

    def on_tray_activate(reason: int) -> None:
        # Same path as the menu entry: readiness runs off the GUI thread and
        # every failure is logged + toasted by _run_in_thread. Nothing may
        # raise out of this slot, or the tray event loop would abort.
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            on_desktop()

    tray.activated.connect(on_tray_activate)

    app.aboutToQuit.connect(closing.set)
    app.aboutToQuit.connect(idle_stop.set)
    sys.exit(app.exec())
