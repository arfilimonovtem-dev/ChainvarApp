"""The app's terminal pane: a shell on a pseudo-terminal, drawn with Qt.

vt.Screen does the terminal emulation; this widget starts the shell, moves
bytes between it and the Screen, paints the cells and turns key presses into
the bytes a terminal sends.

Keys:  Ctrl+Shift+C copy, Ctrl+Shift+V / Shift+Insert / middle click paste,
       Shift+PageUp/PageDown or the mouse wheel scroll back,
       Ctrl+Plus / Ctrl+Minus change the font size.
"""

from __future__ import annotations

import codecs
import fcntl
import os
import signal
import struct
import subprocess
import sys
import termios
from pathlib import Path

from chainvar.app import theme
from chainvar.app.qt import QAction, Qt, QtCore, QtGui, QtWidgets, Signal, event_pos
from chainvar.app.vt import BG, BOLD, FG, ITALIC, REVERSE, UNDERLINE, WIDE_TAIL, Screen, xterm_256

# Started in place of the shell: a fresh one-thread Python makes the
# pseudo-terminal the controlling terminal of a new session, then becomes the
# shell. (Doing this between fork and exec of the multi-threaded app is
# unsafe; a pty must be the controlling terminal for Ctrl+C and job control.)
_TRAMPOLINE = ("import os,sys,fcntl,termios\n"
               "os.setsid()\n"
               "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
               "os.execvp(sys.argv[1], sys.argv[1:])\n")

_KEYS = Qt.Key
_MOD = Qt.KeyboardModifier

# key -> (normal, application-cursor-mode) sequences
_CURSOR_KEYS = {
    _KEYS.Key_Up: ("\x1b[A", "\x1bOA"), _KEYS.Key_Down: ("\x1b[B", "\x1bOB"),
    _KEYS.Key_Right: ("\x1b[C", "\x1bOC"), _KEYS.Key_Left: ("\x1b[D", "\x1bOD"),
    _KEYS.Key_Home: ("\x1b[H", "\x1bOH"), _KEYS.Key_End: ("\x1b[F", "\x1bOF"),
}
_TILDE_KEYS = {
    _KEYS.Key_Insert: 2, _KEYS.Key_Delete: 3, _KEYS.Key_PageUp: 5, _KEYS.Key_PageDown: 6,
    _KEYS.Key_F5: 15, _KEYS.Key_F6: 17, _KEYS.Key_F7: 18, _KEYS.Key_F8: 19,
    _KEYS.Key_F9: 20, _KEYS.Key_F10: 21, _KEYS.Key_F11: 23, _KEYS.Key_F12: 24,
}
_SS3_KEYS = {_KEYS.Key_F1: "P", _KEYS.Key_F2: "Q", _KEYS.Key_F3: "R", _KEYS.Key_F4: "S"}


def _modifier_param(mods) -> int:
    """xterm's modifier parameter: 1 + shift + 2*alt + 4*ctrl."""
    return (1 + (1 if mods & _MOD.ShiftModifier else 0) + (2 if mods & _MOD.AltModifier else 0)
            + (4 if mods & _MOD.ControlModifier else 0))


def key_sequence(key: int, mods, text: str, app_cursor: bool) -> str | None:
    """The bytes (as str) a terminal sends for a key press; None = not handled."""
    ctrl = bool(mods & _MOD.ControlModifier)
    alt = bool(mods & _MOD.AltModifier)
    param = _modifier_param(mods)
    if key in _CURSOR_KEYS:
        normal, app = _CURSOR_KEYS[key]
        if param > 1:
            return f"\x1b[1;{param}{normal[-1]}"
        return app if app_cursor else normal
    if key in _TILDE_KEYS:
        n = _TILDE_KEYS[key]
        return f"\x1b[{n};{param}~" if param > 1 else f"\x1b[{n}~"
    if key in _SS3_KEYS:
        return f"\x1b[1;{param}{_SS3_KEYS[key]}" if param > 1 else f"\x1bO{_SS3_KEYS[key]}"
    if key in (_KEYS.Key_Return, _KEYS.Key_Enter):
        return "\x1b\r" if alt else "\r"
    if key == _KEYS.Key_Backspace:
        return ("\x1b" if alt else "") + ("\x08" if ctrl else "\x7f")
    if key == _KEYS.Key_Backtab or (key == _KEYS.Key_Tab and mods & _MOD.ShiftModifier):
        return "\x1b[Z"
    if key == _KEYS.Key_Tab:
        return "\t"
    if key == _KEYS.Key_Escape:
        return "\x1b"
    if ctrl:
        if _KEYS.Key_A <= key <= _KEYS.Key_Z:
            return ("\x1b" if alt else "") + chr(key - _KEYS.Key_A + 1)
        special = {_KEYS.Key_Space: "\x00", _KEYS.Key_At: "\x00", _KEYS.Key_BracketLeft: "\x1b",
                   _KEYS.Key_Backslash: "\x1c", _KEYS.Key_BracketRight: "\x1d",
                   _KEYS.Key_AsciiCircum: "\x1e", _KEYS.Key_Underscore: "\x1f",
                   _KEYS.Key_Slash: "\x1f", _KEYS.Key_Minus: "\x1f"}
        if key in special:
            return special[key]
    if text:
        return ("\x1b" + text) if alt and not ctrl else text
    return None


class TerminalWidget(QtWidgets.QWidget):
    """A terminal running `command` (a shell) in `cwd`."""

    exited = Signal(int)
    titleChanged = Signal(str)

    def __init__(self, command: list[str], env: dict[str, str] | None = None,
                 cwd: Path | None = None, font_size: int = 10, history: int = 5000,
                 parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.command, self.env, self.cwd = command, env, cwd
        self.screen = Screen(24, 80, history=history)
        self.proc: subprocess.Popen | None = None
        self.master: int | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._outbuf = b""
        self._read_notifier = self._write_notifier = None
        self._update_pending = False
        self._scroll = 0             # lines scrolled back from the bottom
        self._sel_start = self._sel_end = None    # (absolute line, column)
        self._selecting = False
        self._exit_code: int | None = None
        self._title = ""

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.DefaultContextMenu)
        self.setMinimumSize(200, 80)

        self.scrollbar = QtWidgets.QScrollBar(Qt.Orientation.Vertical, self)
        self.scrollbar.setCursor(Qt.CursorShape.ArrowCursor)
        self.scrollbar.valueChanged.connect(self._on_scrollbar)
        self._set_font(font_size)

        self._poll = QtCore.QTimer(self)
        self._poll.setInterval(500)
        self._poll.timeout.connect(self._check_exit)

    # ------------------------------------------------------------------ font & colours
    @staticmethod
    def monospace_font() -> QtGui.QFont:
        """The desktop's fixed-width font, or the first monospace family installed.

        Cells are drawn in runs at fixed positions, so a proportional font
        (what some platforms return for "fixed") would misplace text.
        """
        font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        if QtGui.QFontInfo(font).fixedPitch():
            return font
        families = set(QtGui.QFontDatabase().families())
        for family in ("DejaVu Sans Mono", "Ubuntu Mono", "Liberation Mono", "Noto Sans Mono",
                       "Noto Mono", "Source Code Pro", "Hack", "Monospace", "Courier New",
                       "Courier"):
            if family in families:
                candidate = QtGui.QFont(family)
                if QtGui.QFontInfo(candidate).fixedPitch():
                    return candidate
        font = QtGui.QFont("Monospace")
        font.setStyleHint(QtGui.QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        return font

    def _set_font(self, size: int) -> None:
        font = self.monospace_font()
        font.setPointSize(max(6, min(32, size)))
        font.setKerning(False)
        self.font_size = font.pointSize()
        self._fonts = {}
        for bold in (False, True):
            for italic in (False, True):
                f = QtGui.QFont(font)
                f.setBold(bold)
                f.setItalic(italic)
                self._fonts[bold, italic] = f
        fm = QtGui.QFontMetricsF(font)
        self.cell_w = fm.horizontalAdvance("M")
        self.cell_h = float(int(fm.height() + 0.999))
        self.ascent = fm.ascent()
        self._recompute_grid()
        self.update()

    def zoom(self, delta: int) -> None:
        self._set_font(self.font_size + delta)

    _palette = [QtGui.QColor(c) for c in theme.TERMINAL_PALETTE]
    _default_fg = QtGui.QColor(theme.TERMINAL_FG)
    _default_bg = QtGui.QColor(theme.TERMINAL_BG)
    _select_bg = QtGui.QColor(theme.YELLOW_SELECT)

    def _color(self, value, default: QtGui.QColor) -> QtGui.QColor:
        if value is None:
            return default
        if isinstance(value, tuple):
            return QtGui.QColor(*value)
        if value < 16:
            return self._palette[value]
        return QtGui.QColor(*xterm_256(value))

    # ------------------------------------------------------------------ process
    def start(self) -> None:
        """Start (or restart) the shell."""
        self.stop()
        self.screen.reset()
        self._scroll = 0
        self._exit_code = None
        master, slave = os.openpty()
        self.master = master
        self._apply_winsize()
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _TRAMPOLINE, *self.command],
                stdin=slave, stdout=slave, stderr=slave, env=self.env,
                cwd=str(self.cwd) if self.cwd else None, close_fds=True)
        except OSError as exc:
            os.close(slave)
            self._close_master()
            self.screen.feed(f"Cannot start {self.command[0]}: {exc}\r\n")
            self.update()
            return
        os.close(slave)
        os.set_blocking(master, False)
        self._read_notifier = QtCore.QSocketNotifier(master, QtCore.QSocketNotifier.Type.Read,
                                                     self)
        self._read_notifier.activated.connect(self._on_readable)
        self._write_notifier = QtCore.QSocketNotifier(master,
                                                      QtCore.QSocketNotifier.Type.Write, self)
        self._write_notifier.setEnabled(False)
        self._write_notifier.activated.connect(self._flush)
        self._poll.start()
        self.update()

    def stop(self) -> None:
        """End the shell (SIGHUP to its session, as when a terminal window closes)."""
        self._poll.stop()
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGHUP)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self.proc.wait(1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                self.proc.wait(1.0)
        self.proc = None
        self._close_master()

    def _close_master(self) -> None:
        for n in (self._read_notifier, self._write_notifier):
            if n is not None:
                n.setEnabled(False)
                n.deleteLater()
        self._read_notifier = self._write_notifier = None
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None
        self._outbuf = b""

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _check_exit(self) -> None:
        if self.proc is not None and self.proc.poll() is not None:
            self._drain()
            code = self.proc.returncode
            self.proc = None
            self._close_master()
            self._poll.stop()
            self._exit_code = code
            self.screen.feed("\x1b[0m\r\n[The shell has ended. Press Enter to start a new "
                             "one.]\r\n")
            self._schedule_update()
            self.exited.emit(code)

    def _drain(self) -> None:
        while self.master is not None:
            try:
                data = os.read(self.master, 65536)
            except (BlockingIOError, OSError):
                break
            if not data:
                break
            self._process(data)

    def _on_readable(self) -> None:
        if self.master is None:
            return
        try:
            data = os.read(self.master, 65536)
        except BlockingIOError:
            return
        except OSError:          # EIO: the shell closed the terminal
            if self._read_notifier is not None:
                self._read_notifier.setEnabled(False)
            self._check_exit()
            return
        if not data:
            self._check_exit()
            return
        self._process(data)

    def _process(self, data: bytes) -> None:
        self.screen.feed(self._decoder.decode(data))
        if self.screen.responses:
            self.write("".join(self.screen.responses))
            self.screen.responses.clear()
        if self.screen.scrolled:
            if self._scroll:     # keep looking at the same lines while scrolled back
                self._scroll = min(self._scroll + self.screen.scrolled,
                                   len(self.screen.history))
            self.screen.scrolled = 0
        if self.screen.title != self._title:
            self._title = self.screen.title
            self.titleChanged.emit(self._title)
        self._schedule_update()

    def write(self, text: str | bytes) -> None:
        """Send input to the shell."""
        if self.master is None:
            return
        self._outbuf += text.encode() if isinstance(text, str) else text
        self._flush()

    def _flush(self) -> None:
        while self._outbuf and self.master is not None:
            try:
                n = os.write(self.master, self._outbuf[:4096])
            except BlockingIOError:
                break
            except OSError:
                self._outbuf = b""
                break
            self._outbuf = self._outbuf[n:]
        if self._write_notifier is not None:
            self._write_notifier.setEnabled(bool(self._outbuf))

    def run_command(self, command: str) -> None:
        """Type a command line into the shell and press Enter."""
        self.write(command + "\r")

    # ------------------------------------------------------------------ geometry
    def _text_area(self) -> QtCore.QRectF:
        sb = self.scrollbar.sizeHint().width()
        return QtCore.QRectF(4, 2, max(1, self.width() - sb - 6), max(1, self.height() - 4))

    def _recompute_grid(self) -> None:
        area = self._text_area()
        cols = max(2, int(area.width() // self.cell_w))
        rows = max(1, int(area.height() // self.cell_h))
        if (rows, cols) != (self.screen.rows, self.screen.cols):
            self.screen.resize(rows, cols)
            self._apply_winsize()
        self._update_scrollbar()

    def _apply_winsize(self) -> None:
        if self.master is None:
            return
        size = struct.pack("HHHH", self.screen.rows, self.screen.cols,
                           int(self.screen.cols * self.cell_w), int(self.screen.rows * self.cell_h))
        try:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, size)
        except OSError:
            pass

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        sb = self.scrollbar.sizeHint().width()
        self.scrollbar.setGeometry(self.width() - sb, 0, sb, self.height())
        self._recompute_grid()
        super().resizeEvent(event)

    # ------------------------------------------------------------------ scrollback
    def _update_scrollbar(self) -> None:
        h = len(self.screen.history)
        self._scroll = min(self._scroll, h)
        self.scrollbar.blockSignals(True)
        self.scrollbar.setRange(0, h)
        self.scrollbar.setPageStep(self.screen.rows)
        self.scrollbar.setValue(h - self._scroll)
        self.scrollbar.blockSignals(False)

    def _on_scrollbar(self, value: int) -> None:
        self._scroll = len(self.screen.history) - value
        self.update()

    def scroll_lines(self, n: int) -> None:
        """Scroll the view back (n > 0) or forward (n < 0)."""
        self._scroll = max(0, min(len(self.screen.history), self._scroll + n))
        self._update_scrollbar()
        self.update()

    def _visible_line(self, row: int) -> tuple[list, int]:
        """Cells shown on screen row `row`, and that line's absolute index."""
        h = len(self.screen.history)
        absolute = h - self._scroll + row
        if absolute < h:
            return self.screen.history[absolute][0], absolute
        return self.screen.lines[absolute - h], absolute

    def _line_at(self, absolute: int) -> tuple[list, bool]:
        h = len(self.screen.history)
        if absolute < h:
            return self.screen.history[absolute]
        y = absolute - h
        return self.screen.lines[y], self.screen.wrapped[y]

    # ------------------------------------------------------------------ painting
    def _schedule_update(self) -> None:
        if not self._update_pending:
            self._update_pending = True
            QtCore.QTimer.singleShot(8, self._do_update)

    def _do_update(self) -> None:
        self._update_pending = False
        self._update_scrollbar()
        self.update()

    def _selection_range(self):
        if self._sel_start is None or self._sel_end is None or self._sel_start == self._sel_end:
            return None
        return tuple(sorted((self._sel_start, self._sel_end)))

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QtGui.QPainter(self)
        p.fillRect(self.rect(), self._default_bg)
        area = self._text_area()
        x0, y0 = area.left(), area.top()
        cw, ch = self.cell_w, self.cell_h
        sel = self._selection_range()
        scr = self.screen
        for row in range(scr.rows):
            cells, absolute = self._visible_line(row)
            y = y0 + row * ch
            col = 0
            ncols = min(len(cells), scr.cols)
            while col < ncols:
                char, style = cells[col]
                if char == WIDE_TAIL:
                    col += 1
                    continue
                selected = sel is not None and sel[0] <= (absolute, col) < sel[1]
                # a run of cells with the same look
                end = col + 1
                if len(char) == 1 and ord(char) < 0x2E80:
                    while end < ncols:
                        c2, s2 = cells[end]
                        if s2 != style or c2 == WIDE_TAIL or len(c2) != 1 or ord(c2) >= 0x2E80:
                            break
                        if sel is not None and (sel[0] <= (absolute, end) < sel[1]) != selected:
                            break
                        end += 1
                width = end - col
                if end < ncols and cells[end][0] == WIDE_TAIL:
                    width += 1
                fg = self._color(style[FG], self._default_fg)
                bg = self._color(style[BG], self._default_bg) if style[BG] is not None else None
                if style[REVERSE]:
                    fg, bg = (bg or self._default_bg), fg
                if style[BOLD] and isinstance(style[FG], int) and style[FG] < 8:
                    fg = self._palette[style[FG] + 8]
                if selected:
                    bg, fg = self._select_bg, self._default_fg
                rect = QtCore.QRectF(x0 + col * cw, y, width * cw, ch)
                if bg is not None:
                    p.fillRect(rect, bg)
                text = "".join(c for c, _ in cells[col:end])
                if text.strip():
                    p.setFont(self._fonts[bool(style[BOLD]), bool(style[ITALIC])])
                    p.setPen(fg)
                    p.drawText(QtCore.QPointF(rect.left(), y + self.ascent), text)
                if style[UNDERLINE]:
                    p.setPen(fg)
                    p.drawLine(QtCore.QPointF(rect.left(), y + ch - 1),
                               QtCore.QPointF(rect.right(), y + ch - 1))
                col = end
        # cursor
        c = scr.cursor
        if self._scroll == 0 and scr.cursor_visible and self.master is not None:
            rect = QtCore.QRectF(x0 + c.x * cw, y0 + c.y * ch, cw, ch)
            cursor_color = QtGui.QColor(theme.TERMINAL_CURSOR)
            if self.hasFocus():
                p.fillRect(rect, cursor_color)
                char = scr.lines[c.y][c.x][0]
                if char.strip() and char != WIDE_TAIL:
                    p.setPen(self._default_bg)
                    p.setFont(self._fonts[False, False])
                    p.drawText(QtCore.QPointF(rect.left(), rect.top() + self.ascent), char)
            else:
                p.setPen(cursor_color)
                p.drawRect(rect.adjusted(0.5, 0.5, -1, -1))
        p.end()

    # ------------------------------------------------------------------ keyboard
    def event(self, ev) -> bool:
        # Tab must reach the shell (completion), not move the focus.
        if ev.type() == QtCore.QEvent.Type.KeyPress and ev.key() in (_KEYS.Key_Tab,
                                                                      _KEYS.Key_Backtab):
            self.keyPressEvent(ev)
            return True
        return super().event(ev)

    def keyPressEvent(self, ev) -> None:  # noqa: N802
        key, mods = ev.key(), ev.modifiers()
        ctrl_shift = (mods & _MOD.ControlModifier) and (mods & _MOD.ShiftModifier)
        if ctrl_shift and key == _KEYS.Key_C:
            self.copy()
            return
        if (ctrl_shift and key == _KEYS.Key_V) or (mods & _MOD.ShiftModifier
                                                   and key == _KEYS.Key_Insert):
            self.paste()
            return
        if mods & _MOD.ShiftModifier and key in (_KEYS.Key_PageUp, _KEYS.Key_PageDown):
            step = max(1, self.screen.rows - 1)
            self.scroll_lines(step if key == _KEYS.Key_PageUp else -step)
            return
        if mods & _MOD.ControlModifier and key in (_KEYS.Key_Plus, _KEYS.Key_Equal):
            self.zoom(+1)
            return
        if mods & _MOD.ControlModifier and key == _KEYS.Key_Minus and not ctrl_shift:
            self.zoom(-1)
            return
        if self.master is None and self._exit_code is not None:
            if key in (_KEYS.Key_Return, _KEYS.Key_Enter):
                self.start()
            return
        seq = key_sequence(key, mods, ev.text(), self.screen.app_cursor_keys)
        if seq is None:
            super().keyPressEvent(ev)
            return
        self._sel_start = self._sel_end = None
        if self._scroll:
            self._scroll = 0
            self._update_scrollbar()
        self.write(seq)
        self.update()

    def inputMethodEvent(self, ev) -> None:  # noqa: N802
        if ev.commitString():
            self.write(ev.commitString())
        ev.accept()

    def focusInEvent(self, ev) -> None:  # noqa: N802
        self.update()
        super().focusInEvent(ev)

    def focusOutEvent(self, ev) -> None:  # noqa: N802
        self.update()
        super().focusOutEvent(ev)

    # ------------------------------------------------------------------ mouse
    def _cell_at(self, pos: QtCore.QPoint) -> tuple[int, int]:
        area = self._text_area()
        col = int((pos.x() - area.left()) / self.cell_w + 0.5)
        row = int((pos.y() - area.top()) // self.cell_h)
        row = max(0, min(self.screen.rows - 1, row))
        col = max(0, min(self.screen.cols, col))
        return self._visible_line(row)[1], col

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        if ev.button() == Qt.MouseButton.LeftButton:
            self._sel_start = self._sel_end = self._cell_at(event_pos(ev))
            self._selecting = True
            self.update()
        elif ev.button() == Qt.MouseButton.MiddleButton:
            self.paste(QtGui.QClipboard.Mode.Selection)
        else:
            super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        if self._selecting:
            self._sel_end = self._cell_at(event_pos(ev))
            self.update()

    def mouseReleaseEvent(self, ev) -> None:  # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton and self._selecting:
            self._selecting = False
            text = self.selected_text()
            if text:
                QtWidgets.QApplication.clipboard().setText(text, QtGui.QClipboard.Mode.Selection)

    def mouseDoubleClickEvent(self, ev) -> None:  # noqa: N802
        if ev.button() != Qt.MouseButton.LeftButton:
            return
        absolute, col = self._cell_at(event_pos(ev))
        cells, _ = self._line_at(absolute)
        col = min(col, len(cells) - 1)

        def is_word(c: str) -> bool:
            return c.isalnum() or c in "-_./~:@%+=,"

        if not is_word(cells[col][0]):
            return
        start = end = col
        while start > 0 and is_word(cells[start - 1][0]):
            start -= 1
        while end < len(cells) and is_word(cells[end][0]):
            end += 1
        self._sel_start, self._sel_end = (absolute, start), (absolute, end)
        self._selecting = False
        QtWidgets.QApplication.clipboard().setText(self.selected_text(),
                                                   QtGui.QClipboard.Mode.Selection)
        self.update()

    def wheelEvent(self, ev) -> None:  # noqa: N802
        steps = ev.angleDelta().y() / 40     # three lines per wheel notch
        n = int(steps) or (1 if steps > 0 else -1 if steps < 0 else 0)
        if self.screen.alt_active:
            # full-screen programs (less, man): the wheel moves through them
            arrow = _CURSOR_KEYS[_KEYS.Key_Up if n > 0 else _KEYS.Key_Down]
            self.write((arrow[1] if self.screen.app_cursor_keys else arrow[0]) * abs(n))
        else:
            self.scroll_lines(n)
        ev.accept()

    # ------------------------------------------------------------------ clipboard
    def selected_text(self) -> str:
        sel = self._selection_range()
        if sel is None:
            return ""
        (l1, c1), (l2, c2) = sel
        out = []
        for absolute in range(l1, l2 + 1):
            cells, wrapped = self._line_at(absolute)
            start = c1 if absolute == l1 else 0
            end = c2 if absolute == l2 else len(cells)
            text = "".join(c for c, _ in cells[start:end] if c != WIDE_TAIL)
            if absolute != l2 and wrapped:
                out.append(text)
            else:
                out.append(text.rstrip() + ("\n" if absolute != l2 else ""))
        return "".join(out)

    def copy(self) -> None:
        text = self.selected_text()
        if text:
            QtWidgets.QApplication.clipboard().setText(text)

    def paste(self, mode=None) -> None:
        cb = QtWidgets.QApplication.clipboard()
        text = cb.text(mode) if mode is not None else cb.text()
        if not text:
            return
        text = text.replace("\r\n", "\r").replace("\n", "\r")
        if self.screen.bracketed_paste:
            text = "\x1b[200~" + text.replace("\x1b", "") + "\x1b[201~"
        self.write(text)

    def clear_scrollback(self) -> None:
        self.screen.history.clear()
        self._scroll = 0
        self._update_scrollbar()
        self.update()

    def contextMenuEvent(self, ev) -> None:  # noqa: N802
        menu = QtWidgets.QMenu(self)
        for label, slot, enabled in (
                ("Copy", self.copy, bool(self.selected_text())),
                ("Paste", self.paste, bool(QtWidgets.QApplication.clipboard().text())),
                (None, None, None),
                ("Clear scrollback", self.clear_scrollback, True),
                ("Bigger font", lambda: self.zoom(+1), True),
                ("Smaller font", lambda: self.zoom(-1), True),
                (None, None, None),
                ("Restart shell", self.start, True)):
            if label is None:
                menu.addSeparator()
                continue
            act = QAction(label, menu)
            act.setEnabled(enabled)
            act.triggered.connect(slot)
            menu.addAction(act)
        menu.exec(ev.globalPos())

    def sizeHint(self) -> QtCore.QSize:  # noqa: N802
        return QtCore.QSize(int(self.cell_w * 100), int(self.cell_h * 16))
