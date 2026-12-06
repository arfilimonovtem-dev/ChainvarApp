"""The app's main window: four panes in one window.

    +-----------------------------+-------------------+
    | Structure (VMD display)     | VMD controls      |
    |                             | (VMD Main)        |
    |                             +-------------------+
    +-----------------------------+ Mutation table    |
    | Terminal                    |                   |
    +-----------------------------+-------------------+

VMD runs as its own program; its two windows are embedded with Qt's
QWindow.fromWinId (X11 only). Without X11 (or if embedding fails) VMD still
starts, in its own windows, and everything else works the same.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import time
from pathlib import Path

from chainvar import __version__
from chainvar.app import config, inbox, shell
from chainvar.app.guide import GuideWindow
from chainvar.app.qt import API, QT_VERSION, QAction, Qt, QtCore, QtGui, QtWidgets, Signal
from chainvar.app.table import MutationTable
from chainvar.app.terminal import TerminalWidget
from chainvar.app.vmd import (
    DISPLAY_TITLE_RE,
    MAIN_TITLE,
    VmdProcess,
    highlight_command,
    load_scene_command,
    locate_vmd,
    residue_selections,
    scene_structure,
    selection_for,
)

log = logging.getLogger(__name__)

ICON_PATH = Path(__file__).parent / "icons" / "chainvar.svg"
VMD_URL = "https://www.ks.uiuc.edu/Research/vmd/"


def app_icon() -> QtGui.QIcon:
    return QtGui.QIcon(str(ICON_PATH)) if ICON_PATH.is_file() else QtGui.QIcon()


# ---------------------------------------------------------------------- panes
class ElidedLabel(QtWidgets.QLabel):
    """A label that shortens its text with '...' to the space it gets."""

    def __init__(self, text: str = "", parent=None, objectName: str = "") -> None:  # noqa: N803
        super().__init__(parent, objectName=objectName)
        self._full = ""
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                           QtWidgets.QSizePolicy.Policy.Preferred)
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        self._full = text
        self.setToolTip(text)
        self.setText(text)
        self.update()

    def full_text(self) -> str:
        return self._full

    def paintEvent(self, ev) -> None:  # noqa: N802
        p = QtGui.QPainter(self)
        p.setPen(self.palette().color(QtGui.QPalette.ColorRole.WindowText))
        text = self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight,
                                             self.width())
        p.drawText(self.rect(), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   text)
        p.end()


class Pane(QtWidgets.QFrame):
    """A white card with a yellow title bar."""

    def __init__(self, title: str, body: QtWidgets.QWidget, parent=None) -> None:
        super().__init__(parent, objectName="Pane")
        self.header = QtWidgets.QWidget(objectName="PaneHeader")
        self.title = QtWidgets.QLabel(title, objectName="PaneTitle")
        self.subtitle = ElidedLabel("", objectName="PaneSubtitle")
        self.header_layout = QtWidgets.QHBoxLayout(self.header)
        self.header_layout.setContentsMargins(10, 3, 6, 3)
        self.header_layout.addWidget(self.title)
        self.header_layout.addWidget(self.subtitle, 1)
        self.body = QtWidgets.QWidget(objectName="PaneBody")
        body_layout = QtWidgets.QVBoxLayout(self.body)
        body_layout.setContentsMargins(1, 1, 1, 1)
        body_layout.addWidget(body)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.header)
        lay.addWidget(self.body, 1)

    def add_button(self, text: str, tooltip: str, slot) -> QtWidgets.QToolButton:
        b = QtWidgets.QToolButton()
        b.setText(text)
        b.setToolTip(tooltip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(slot)
        self.header_layout.addWidget(b)
        return b

    def add_widget(self, widget: QtWidgets.QWidget) -> None:
        self.header_layout.addWidget(widget)

    def set_subtitle(self, text: str) -> None:
        self.subtitle.set_full_text(f"  {text}" if text else "")


class EmbedSlot(QtWidgets.QStackedWidget):
    """Holds an embedded VMD window, or a message with buttons while there is none."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.message_page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(self.message_page)
        lay.addStretch(1)
        self.message = QtWidgets.QLabel("", objectName="Placeholder")
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        self.message.setOpenExternalLinks(True)
        self.message.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(self.message)
        self.buttons = QtWidgets.QHBoxLayout()
        self.buttons.addStretch(1)
        self.buttons.addStretch(1)
        lay.addLayout(self.buttons)
        lay.addStretch(1)
        self.addWidget(self.message_page)
        self.container: QtWidgets.QWidget | None = None

    def show_message(self, html: str, buttons: list[tuple[str, object]] = ()) -> None:
        self.message.setText(html)
        while self.buttons.count() > 2:
            item = self.buttons.takeAt(1)
            if item.widget():
                item.widget().deleteLater()
        for text, slot in buttons:
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(slot)
            self.buttons.insertWidget(self.buttons.count() - 1, b)
        self.setCurrentWidget(self.message_page)

    def embed(self, window_id: int) -> None:
        self.release()
        foreign = QtGui.QWindow.fromWinId(window_id)
        self.container = QtWidgets.QWidget.createWindowContainer(foreign, self)
        self.container.setMinimumSize(80, 80)
        self.container.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.addWidget(self.container)
        self.setCurrentWidget(self.container)

    def release(self) -> None:
        if self.container is not None:
            self.removeWidget(self.container)
            self.container.deleteLater()
            self.container = None


# ---------------------------------------------------------------------- VMD glue
class VmdEmbedder(QtCore.QObject):
    """Starts VMD, waits for its two windows, takes them from the window manager."""

    status = Signal(str)
    windowsReady = Signal(int, int)       # VMD Main, OpenGL display (0 = not found)
    stopped = Signal(int)

    FIND_TIMEOUT = 45.0       # seconds; VMD with many plugins starts slowly
    DISPLAY_GRACE = 6.0       # after VMD Main appeared, wait this long for the display

    def __init__(self, executable: str, log_path: Path, env: dict, embed: bool,
                 parent=None) -> None:
        super().__init__(parent)
        self.executable, self.log_path, self.env, self.embed = executable, log_path, env, embed
        self.vmd: VmdProcess | None = None
        self.x = None
        self._before: set[int] = set()
        self._found: dict[str, int] = {}
        self._t0 = 0.0
        self._main_seen_at: float | None = None
        self._find_timer = QtCore.QTimer(self, interval=150, timeout=self._find)
        self._release_timer = QtCore.QTimer(self, interval=50, timeout=self._check_released)
        self._watch_timer = QtCore.QTimer(self, interval=700, timeout=self._watch)
        self._release_deadline = 0.0

    def start(self) -> None:
        if self.embed:
            try:
                from chainvar.app.x11 import Display
                self.x = self.x or Display()
                self._before = set(self.x.client_windows())
            except OSError as exc:
                log.warning("X11 not available, VMD opens in its own windows: %s", exc)
                self.embed = False
        self.vmd = VmdProcess(self.executable, self.log_path, env=self.env,
                              runtime=config.runtime_dir())
        self._found, self._t0, self._main_seen_at = {}, time.monotonic(), None
        self._watch_timer.start()
        if self.embed:
            self.status.emit("Starting VMD...")
            self._find_timer.start()
        else:
            self.status.emit("VMD runs in its own windows")

    def send(self, tcl: str) -> bool:
        ok = self.vmd is not None and self.vmd.send(tcl)
        log.info("to VMD%s: %s", "" if ok else " (not running, dropped)",
                 " | ".join(tcl.strip().splitlines())[:300])
        return ok

    def running(self) -> bool:
        return self.vmd is not None and self.vmd.running()

    def stop(self) -> None:
        self._find_timer.stop()
        self._release_timer.stop()
        self._watch_timer.stop()
        if self.vmd is not None:
            self.vmd.stop()

    def _watch(self) -> None:
        if self.vmd is not None and not self.vmd.running():
            self._watch_timer.stop()
            self._find_timer.stop()
            self.stopped.emit(self.vmd.proc.returncode)

    def _find(self) -> None:
        from chainvar.app.x11 import process_tree

        pids = process_tree(self.vmd.pid)
        for w in self.x.client_windows():
            if w in self._before or w in self._found.values():
                continue
            pid = self.x.window_pid(w)
            if pid is not None and pid not in pids:
                continue          # someone else's VMD started at the same moment
            name = self.x.window_name(w)
            if name == MAIN_TITLE:
                self._found["main"] = w
                self._main_seen_at = self._main_seen_at or time.monotonic()
            elif DISPLAY_TITLE_RE.match(name):
                self._found["display"] = w
        now = time.monotonic()
        done = len(self._found) == 2
        if not done and self._main_seen_at and now - self._main_seen_at > self.DISPLAY_GRACE:
            done = True
        if not done and now - self._t0 > self.FIND_TIMEOUT:
            done = True
        if done:
            self._find_timer.stop()
            if not self._found:
                self.status.emit("VMD started, but its windows were not found; they stay "
                                 "separate")
                return
            for w in self._found.values():
                self.x.unmap(w)
            self._release_deadline = now + 3.0
            self._release_timer.start()

    def _check_released(self) -> None:
        """Wait until the window manager has given the windows back to the root window."""
        released = all(self.x.parent(w) == self.x.root for w in self._found.values())
        if released or time.monotonic() > self._release_deadline:
            self._release_timer.stop()
            self.windowsReady.emit(self._found.get("main", 0), self._found.get("display", 0))
            self.status.emit("VMD ready")


class FocusFollowsMouse(QtCore.QObject):
    """Keyboard focus to an embedded VMD window while the pointer is over it."""

    def __init__(self, display, top_level_id, parent=None) -> None:
        super().__init__(parent)
        self.x = display
        self.top_level_id = top_level_id      # callable -> our top-level X window id
        self.windows: set[int] = set()
        self.inside: int | None = None
        self.notifier = QtCore.QSocketNotifier(display.fileno(),
                                               QtCore.QSocketNotifier.Type.Read, self)
        self.notifier.activated.connect(self._process)
        self.timer = QtCore.QTimer(self, interval=100, timeout=self._process)
        self.timer.start()

    def watch(self, window: int) -> None:
        self.windows.add(window)
        self.x.watch_crossing(window)

    def forget(self) -> None:
        self.windows.clear()
        self.inside = None

    def _process(self) -> None:
        for ev in self.x.pending_crossings():
            if ev.window not in self.windows:
                continue
            top = self.top_level_id()
            active = self.x.active_window()
            if active not in (None, top):
                continue          # another application is active: leave focus alone
            if ev.kind == "enter":
                self.inside = ev.window
                self.x.focus(ev.window)
            elif self.inside == ev.window:
                self.inside = None
                self.x.focus(top)


# ---------------------------------------------------------------------- main window
class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, workspace: Path, settings: config.Settings,
                 original_env: dict[str, str | None] | None = None,
                 start_vmd: bool = True, start_terminal: bool = True,
                 open_result: Path | None = None) -> None:
        super().__init__()
        self.workspace = workspace
        self.settings = settings
        self.original_env = original_env or {}
        self.pyenv = shell.detect_env()
        self.results: list[dict] = []         # loaded this session, oldest first
        self.current: dict | None = None
        self.selections: dict = {}
        self.embedder: VmdEmbedder | None = None
        self.focus_helper: FocusFollowsMouse | None = None
        self.guide: GuideWindow | None = None
        self.run_dir = config.runtime_dir()
        tag = f"{os.getpid()}"
        self.inbox_file = self.run_dir / f"inbox-{tag}.jsonl"
        self.inbox_file.write_text("")
        self.rcfile = self.run_dir / f"bashrc-{tag}"
        self.inbox_reader = inbox.InboxReader(self.inbox_file)

        self.setWindowTitle("chainvar")
        self.setWindowIcon(app_icon())
        self._build_panes()
        self._build_menus()
        self._build_status()
        self._restore_layout()

        self.inbox_timer = QtCore.QTimer(self, interval=300, timeout=self._check_inbox)
        self.inbox_timer.start()
        if start_terminal:
            self.start_terminal()
        if start_vmd:
            QtCore.QTimer.singleShot(0, self.start_vmd)
        else:
            self._vmd_message("VMD is switched off for this window (--no-vmd).")
        if open_result is not None:
            QtCore.QTimer.singleShot(0, lambda: self.open_folder(open_result))

    # ------------------------------------------------------------------ layout
    def _build_panes(self) -> None:
        self.display_slot = EmbedSlot()
        self.main_slot = EmbedSlot()
        self.terminal = TerminalWidget(["bash"], font_size=self.settings.terminal_font_size)
        self.terminal.titleChanged.connect(lambda t: self.terminal_pane.set_subtitle(t))
        self.table = MutationTable()
        self.table.residueClicked.connect(self.highlight_residue)

        self.display_pane = Pane("Structure", self.display_slot)
        self.display_pane.set_subtitle("blue = analysed chain, red = residues with variants, "
                                       "silver = other chains, yellow = selected row")
        self.display_pane.add_button("Reset view", "Fit the whole structure in the view",
                                     lambda: self.send_vmd("display resetview\n"))
        self.vmd_pane = Pane("VMD controls", self.main_slot)
        self.terminal_pane = Pane("Terminal", self.terminal)
        self.terminal_pane.add_button("Restart", "End this shell and start a new one",
                                      self.start_terminal)
        self.table_pane = Pane("Mutation table", self.table)
        self.result_box = QtWidgets.QComboBox()
        self.result_box.setToolTip("Results opened in this window")
        self.result_box.setSizeAdjustPolicy(
            QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.result_box.setMinimumContentsLength(18)
        self.result_box.activated.connect(self._result_chosen)
        self.result_box.hide()
        self.table_pane.add_widget(self.result_box)
        self.table_pane.add_button("Folder", "Open the results folder in the file manager",
                                   self.open_result_folder)

        self.left = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.left.addWidget(self.display_pane)
        self.left.addWidget(self.terminal_pane)
        self.right = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.right.addWidget(self.vmd_pane)
        self.right.addWidget(self.table_pane)
        self.outer = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        self.outer.addWidget(self.left)
        self.outer.addWidget(self.right)
        for s in (self.left, self.right, self.outer):
            s.setChildrenCollapsible(False)
            s.setHandleWidth(7)
        central = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(central)
        lay.setContentsMargins(6, 6, 6, 4)
        lay.addWidget(self.outer)
        self.setCentralWidget(central)

    def _default_layout(self) -> None:
        screen = QtWidgets.QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QtCore.QRect(0, 0, 1600, 950)
        w, h = min(1700, avail.width()), min(1000, avail.height())
        self.resize(w, h)
        self.outer.setSizes([int(w * 0.62), int(w * 0.38)])
        self.left.setSizes([int(h * 0.64), int(h * 0.36)])
        self.right.setSizes([int(h * 0.56), int(h * 0.44)])

    def _restore_layout(self) -> None:
        self._default_layout()
        s = self.settings
        if s.geometry:
            self.restoreGeometry(QtCore.QByteArray.fromBase64(s.geometry.encode()))
        for name, splitter in (("outer", self.outer), ("left", self.left),
                               ("right", self.right)):
            state = s.splitters.get(name)
            if state:
                splitter.restoreState(QtCore.QByteArray.fromBase64(state.encode()))

    def reset_layout(self) -> None:
        self.settings.geometry = None
        self.settings.splitters = {}
        self.showNormal()
        self._default_layout()

    def _save_layout(self) -> None:
        self.settings.geometry = bytes(self.saveGeometry().toBase64()).decode()
        self.settings.splitters = {
            name: bytes(sp.saveState().toBase64()).decode()
            for name, sp in (("outer", self.outer), ("left", self.left), ("right", self.right))}
        self.settings.terminal_font_size = self.terminal.font_size

    # ------------------------------------------------------------------ menus
    def _action(self, menu, text, slot, shortcut=None, tip=None) -> QAction:
        act = QAction(text, self)
        if shortcut:
            act.setShortcut(QtGui.QKeySequence(shortcut))
            act.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        if tip:
            act.setStatusTip(tip)
        act.triggered.connect(slot)
        menu.addAction(act)
        return act

    def _build_menus(self) -> None:
        bar = self.menuBar()
        m = bar.addMenu("&File")
        self._action(m, "&Open results folder...", self.choose_result_folder, "Ctrl+O",
                     "Show a folder written by chainvar run")
        self.recent_menu = m.addMenu("Open &recent")
        self.recent_menu.aboutToShow.connect(self._fill_recent)
        m.addSeparator()
        self._action(m, "Change &project folder...", self.choose_workspace,
                     tip="The folder the terminal starts in")
        self._action(m, "Show results folder in file manager", self.open_result_folder)
        m.addSeparator()
        self._action(m, "&Quit", self.close, "Ctrl+Q")

        m = bar.addMenu("&VMD")
        self._action(m, "&Reset view", lambda: self.send_vmd("display resetview\n"))
        self._action(m, "Clear &highlight", lambda: self.send_vmd(highlight_command("")))
        m.addSeparator()
        self._action(m, "Re&start VMD", self.restart_vmd)
        self._action(m, "&Choose VMD program...", self.choose_vmd)
        self._action(m, "Open VMD &log", lambda: self._open_path(self._vmd_log()))

        m = bar.addMenu("&Terminal")
        self._action(m, "&Restart shell", self.start_terminal)
        self._action(m, "Clear &scrollback", self.terminal.clear_scrollback)
        m.addSeparator()
        self._action(m, "&Bigger font", lambda: self.terminal.zoom(+1))
        self._action(m, "&Smaller font", lambda: self.terminal.zoom(-1))

        m = bar.addMenu("&Window")
        self._action(m, "&Reset layout", self.reset_layout)
        self._action(m, "&Full screen", self._toggle_fullscreen, "F11")

        m = bar.addMenu("&Help")
        self._action(m, "&User guide", self.show_user_guide, "F1",
                     "How to use chainvar: the full guide and manual")
        self._action(m, "&Quick start", self.show_quick_start)
        self._action(m, "App &logs folder", lambda: self._open_path(config.state_dir()))
        m.addSeparator()
        self._action(m, "&About chainvar", self.show_about)

    def _build_status(self) -> None:
        sb = self.statusBar()
        self.env_label = QtWidgets.QLabel(f"Python environment: {self.pyenv.describe()}")
        self.ws_label = QtWidgets.QLabel()
        self.vmd_label = QtWidgets.QLabel("VMD: not started")
        for w in (self.env_label, self.ws_label, self.vmd_label):
            sb.addPermanentWidget(w)
        self._update_ws_label()

    def _update_ws_label(self) -> None:
        self.ws_label.setText(f"Project folder: {self.workspace}")

    def _toggle_fullscreen(self) -> None:
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    # ------------------------------------------------------------------ terminal
    def start_terminal(self) -> None:
        if shutil.which("bash") is None:
            self.terminal.screen.feed("bash was not found on this computer; the terminal "
                                      "needs it.\r\n")
            self.terminal.update()
            return
        shell.write_rcfile(self.rcfile, self.pyenv, self.workspace)
        self.terminal.command = shell.shell_command(self.rcfile)
        self.terminal.env = shell.shell_env(restore=self.original_env,
                                            **{inbox.INBOX_ENV: str(self.inbox_file)})
        self.terminal.cwd = self.workspace if self.workspace.is_dir() else Path.home()
        self.terminal.start()
        self.terminal.setFocus()

    def choose_workspace(self) -> None:
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Project folder", str(self.workspace))
        if not d:
            return
        self.workspace = Path(d)
        self.settings.workspace = d
        self.settings.save()
        self._update_ws_label()
        shell.write_rcfile(self.rcfile, self.pyenv, self.workspace)
        if self.terminal.running():
            self.terminal.run_command(f"cd -- {shlex.quote(d)}")

    # ------------------------------------------------------------------ VMD
    def _vmd_log(self) -> Path:
        return config.state_dir() / "vmd.log"

    def _vmd_message(self, html: str, buttons=()) -> None:
        self.display_slot.show_message(html, list(buttons))
        self.main_slot.show_message("VMD's controls appear here once VMD runs.")

    def _embedding_possible(self) -> bool:
        app = QtGui.QGuiApplication.instance()
        return app is not None and app.platformName() == "xcb"

    def start_vmd(self) -> None:
        exe = locate_vmd(self.settings.vmd)
        if exe is None:
            self.vmd_label.setText("VMD: not found")
            self._vmd_message(
                "<b>VMD was not found.</b><br><br>Install it from "
                f"<a href='{VMD_URL}'>{VMD_URL}</a>,<br>or show the app where it is.",
                [("Choose VMD program...", self.choose_vmd), ("Try again", self.start_vmd)])
            return
        self._vmd_message("Starting VMD...")
        env = shell.shell_env(restore=self.original_env)
        env.pop(inbox.INBOX_ENV, None)
        self.embedder = VmdEmbedder(exe, self._vmd_log(), env, self._embedding_possible(), self)
        self.embedder.status.connect(lambda t: self.vmd_label.setText(f"VMD: {t}"))
        self.embedder.windowsReady.connect(self._embed_vmd)
        self.embedder.stopped.connect(self._vmd_stopped)
        try:
            self.embedder.start()
        except OSError as exc:
            self.embedder = None
            self._vmd_message(f"<b>VMD could not start:</b><br>{exc}",
                              [("Choose VMD program...", self.choose_vmd)])
            return
        if not self.embedder.embed:
            self._vmd_message("VMD opened in its own windows (embedding needs an X11 "
                              "session).", [("Restart VMD", self.restart_vmd)])
        if self.current is not None:
            self._load_scene(self.current)

    def _embed_vmd(self, main: int, display: int) -> None:
        if display:
            self.display_slot.embed(display)
        else:
            self.display_slot.show_message("VMD's display window was not found.")
        if main:
            self.main_slot.embed(main)
        x = self.embedder.x if self.embedder else None
        if x is not None:
            if self.focus_helper is None:
                self.focus_helper = FocusFollowsMouse(x, lambda: int(self.winId()), self)
            self.focus_helper.forget()
            for w in (main, display):
                if w:
                    self.focus_helper.watch(w)
        self.vmd_label.setText(f"VMD: {self.embedder.executable}")

    def _vmd_stopped(self, code: int) -> None:
        self.display_slot.release()
        self.main_slot.release()
        if self.focus_helper is not None:
            self.focus_helper.forget()
        self.vmd_label.setText("VMD: closed")
        self._vmd_message("VMD was closed.", [("Start VMD again", self.restart_vmd)])

    def restart_vmd(self) -> None:
        if self.embedder is not None:
            try:
                self.embedder.stopped.disconnect()
            except TypeError:
                pass
            self.embedder.stop()
            self.embedder.deleteLater()
            self.embedder = None
        self.display_slot.release()
        self.main_slot.release()
        self.start_vmd()

    def choose_vmd(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Choose the VMD program (the 'vmd' launcher)", str(Path.home()))
        if not path:
            return
        if not os.access(path, os.X_OK):
            QtWidgets.QMessageBox.warning(self, "chainvar", f"{path} is not a program.")
            return
        self.settings.vmd = path
        self.settings.save()
        self.restart_vmd()

    def send_vmd(self, tcl: str) -> None:
        if self.embedder is not None:
            self.embedder.send(tcl)

    def _load_scene(self, result: dict) -> None:
        script = result.get("vmd_script")
        if script and Path(script).is_file():
            self.send_vmd(load_scene_command(Path(script)))

    def highlight_residue(self, chain: str, residue: str, center: bool) -> None:
        sel = selection_for(self.selections, chain, residue)
        if not sel:
            self.statusBar().showMessage(f"{chain}:{residue} has no coordinates in the "
                                         "structure (not observed)", 4000)
            self.send_vmd(highlight_command(""))
            return
        self.send_vmd(highlight_command(sel, center))
        self.statusBar().showMessage(f"Highlighted {chain}:{residue} in VMD (yellow)", 3000)

    # ------------------------------------------------------------------ results
    def _check_inbox(self) -> None:
        for entry in self.inbox_reader.read_new():
            self.show_result(entry)

    def show_result(self, entry: dict) -> None:
        table = Path(entry["table"])
        if not table.is_file():
            self.statusBar().showMessage(f"{table} not found", 5000)
            return
        self.table.load(table)
        script = entry.get("vmd_script")
        self.selections = {}
        if script:
            structure = scene_structure(Path(script))
            if structure is not None and structure.is_file():
                try:
                    self.selections = residue_selections(structure)
                except (OSError, ValueError, KeyError) as exc:
                    log.warning("Cannot read %s: %s", structure, exc)
        self.current = entry
        self._load_scene(entry)
        title = entry.get("title") or f"chainvar: {table.parent.name}"
        self.setWindowTitle(f"{title} - chainvar")
        label = title.removeprefix("chainvar: ")
        self.table_pane.set_subtitle(label)
        known = [r["table"] for r in self.results]
        if entry["table"] in known:
            self.results.pop(known.index(entry["table"]))
        self.results.append(entry)
        self._fill_result_box()
        self.settings.add_recent(table.parent)
        self.settings.save()
        self.statusBar().showMessage(f"Showing {table.parent}", 5000)

    def _fill_result_box(self) -> None:
        self.result_box.blockSignals(True)
        self.result_box.clear()
        for r in reversed(self.results):
            self.result_box.addItem((r.get("title") or r["table"]).removeprefix("chainvar: "))
        self.result_box.setCurrentIndex(0)
        self.result_box.setVisible(len(self.results) > 1)
        self.result_box.blockSignals(False)

    def _result_chosen(self, index: int) -> None:
        entries = list(reversed(self.results))
        if 0 <= index < len(entries):
            self.show_result(dict(entries[index]))

    def open_folder(self, folder: Path) -> bool:
        from chainvar.view import VMD_SCRIPT

        folder = Path(folder)
        table = folder / "mutation_table.tsv"
        if not table.is_file():
            QtWidgets.QMessageBox.warning(
                self, "chainvar", f"{folder} has no mutation_table.tsv.\n\nChoose a folder "
                "written by `chainvar run` (for example results/7KI0_R).")
            return False
        script = folder / VMD_SCRIPT
        self.show_result({"table": str(table.resolve()),
                          "vmd_script": str(script.resolve()) if script.is_file() else None,
                          "title": f"chainvar: {folder.resolve().name}"})
        return True

    def choose_result_folder(self) -> None:
        start = self.workspace / "results"
        d = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Open results folder", str(start if start.is_dir() else self.workspace))
        if d:
            self.open_folder(Path(d))

    def _fill_recent(self) -> None:
        self.recent_menu.clear()
        recent = [r for r in self.settings.recent if Path(r, "mutation_table.tsv").is_file()]
        if not recent:
            act = self.recent_menu.addAction("(none yet)")
            act.setEnabled(False)
            return
        for r in recent:
            act = self.recent_menu.addAction(r)
            act.triggered.connect(lambda _=False, r=r: self.open_folder(Path(r)))

    def open_result_folder(self) -> None:
        if self.current is None:
            self._open_path(self.workspace)
        else:
            self._open_path(Path(self.current["table"]).parent)

    # ------------------------------------------------------------------ help
    def _open_path(self, path: Path) -> None:
        path = Path(path)
        if not path.exists():
            if path.suffix:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            else:
                path.mkdir(parents=True, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path)))

    def show_user_guide(self) -> None:
        if self.guide is None:
            self.guide = GuideWindow(parent=self)
        self.guide.show()
        self.guide.raise_()
        self.guide.activateWindow()

    def show_quick_start(self) -> None:
        QtWidgets.QMessageBox.information(self, "Quick start", QUICK_START)

    def show_about(self) -> None:
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("About chainvar")
        box.setIconPixmap(app_icon().pixmap(96, 96))
        vmd = self.embedder.executable if self.embedder else (locate_vmd(self.settings.vmd)
                                                              or "not found")
        box.setText(f"<h3>chainvar {__version__}</h3>"
                    "Population variants (gnomAD) on chains of PDB structures.<br>"
                    "Table, VMD and a terminal in one window.")
        box.setInformativeText(
            f"Python environment: {self.pyenv.describe()}<br>"
            f"Python: {self.pyenv.python}<br>"
            f"VMD: {vmd}<br>Project folder: {self.workspace}<br>"
            f"Settings: {config.settings_path()}<br>Logs: {config.state_dir()}<br>"
            f"Qt {QT_VERSION} ({API})<br><br>License: MIT")
        box.exec()

    # ------------------------------------------------------------------ closing
    def closeEvent(self, ev) -> None:  # noqa: N802
        self._save_layout()
        try:
            self.settings.save()
        except OSError as exc:
            log.warning("Cannot save settings: %s", exc)
        self.inbox_timer.stop()
        if self.embedder is not None:
            try:
                self.embedder.stopped.disconnect()
            except TypeError:
                pass
            self.embedder.stop()
        self.display_slot.release()
        self.main_slot.release()
        self.terminal.stop()
        for f in (self.inbox_file, self.rcfile):
            try:
                f.unlink()
            except OSError:
                pass
        super().closeEvent(ev)


QUICK_START = """\
1. In the Terminal pane (bottom left), run for example:
       chainvar run --pdb 7KI0 --chain R --partners P --pass-only
   The terminal already uses the right Python environment and starts in the project folder.

2. When the run finishes, the Mutation table (right) and the Structure (left) show it:
       blue = analysed chain, red = residues with missense or LoF variants,
       silver = other chains.

3. Click a row in the table to highlight that residue in yellow; double-click to centre on it.

4. Reopen earlier results with  chainvar show results/7KI0_R  or File > Open results folder.

VMD's own controls are in the VMD controls pane. Keyboard input goes to a VMD pane while the
mouse is over it. Copy and paste in the terminal: Ctrl+Shift+C / Ctrl+Shift+V.

Everything else is explained in Help > User guide (F1).
"""
