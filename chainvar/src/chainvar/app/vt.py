"""A small terminal emulator core: bytes from a shell in, a grid of styled cells out.

No Qt in here, so it is easy to test. The app's terminal widget feeds the
shell's output to Screen.feed() and paints Screen.line(...).

It understands what a shell session normally produces (TERM=xterm-256color):
readline editing, colours (16, 256 and 24-bit), cursor movement and erasing,
scroll regions, the alternate screen of full-screen programs (less, nano,
top), line drawing characters, and the few queries programs send (cursor
position, device attributes). Anything unknown is ignored, as real
terminals do. Mouse reporting is not implemented: in full-screen programs
the mouse wheel sends arrow keys instead.

Why not a library such as pyte? One dependency less for users to install;
this is about 600 lines and covered by tests (tests/test_app_vt.py).
"""

from __future__ import annotations

import unicodedata
from collections import deque
from dataclasses import dataclass

# A style is an immutable tuple, shared by many cells:
#   (fg, bg, bold, italic, underline, reverse)
# fg/bg: None = default colour, int 0..255 = palette index, (r, g, b) = 24-bit.
Style = tuple
DEFAULT_STYLE: Style = (None, None, False, False, False, False)
FG, BG, BOLD, ITALIC, UNDERLINE, REVERSE = range(6)

# A cell is (character, style). A wide character (CJK, emoji) takes two
# cells: the character, then a WIDE_TAIL placeholder.
WIDE_TAIL = ""
BLANK = (" ", DEFAULT_STYLE)

# DEC special graphics (ESC ( 0): letters become line-drawing characters.
_DEC_GRAPHICS = dict(zip(
    "`abcdefghijklmnopqrstuvwxyz{|}~",
    "◆▒␉␌␍␊°±␤␋┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·",
    strict=True))


def char_width(ch: str) -> int:
    """Cells a character occupies: 0 (combining), 1, or 2 (East Asian wide)."""
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


@dataclass
class Cursor:
    x: int = 0
    y: int = 0
    style: Style = DEFAULT_STYLE
    wrap_pending: bool = False   # the last column was written; wrap on the next char
    charset_g0: str = "B"        # "B" = ASCII, "0" = DEC line drawing
    origin: bool = False         # DECOM: rows count from the scroll region top


class Screen:
    """The character grid of one terminal, plus scrollback.

    lines[y][x] is a cell; wrapped[y] says that line y continues on line y+1
    (used to copy wrapped text as one line). Output that scrolls off the top
    of the main screen goes to `history` (oldest first).
    """

    def __init__(self, rows: int = 24, cols: int = 80, history: int = 5000) -> None:
        self.rows, self.cols = max(1, rows), max(1, cols)
        self.history: deque[list] = deque(maxlen=history)
        self.responses: list[str] = []   # replies to queries, to be written to the shell
        self.title = ""
        self.bell = False
        self.dirty = True
        self.scrolled = 0   # lines pushed to history since the widget last looked
        self._reset_state()

    # ------------------------------------------------------------------ state
    def _reset_state(self) -> None:
        self.lines = [self._blank_line() for _ in range(self.rows)]
        self.wrapped = [False] * self.rows
        self.cursor = Cursor()
        self.saved: Cursor | None = None
        self.top, self.bottom = 0, self.rows - 1    # scroll region, inclusive
        self.tabs = set(range(8, self.cols, 8))
        self.autowrap = True          # DECAWM
        self.insert_mode = False      # IRM
        self.cursor_visible = True    # DECTCEM
        self.app_cursor_keys = False  # DECCKM: arrows send ESC O A instead of ESC [ A
        self.bracketed_paste = False
        self.alt_active = False
        self._main_saved = None       # (lines, wrapped, cursor) while the alt screen is on
        self._last_char = " "
        self._state = "ground"
        self._params = ""
        self._inter = ""
        self._osc = ""
        self.dirty = True

    def reset(self) -> None:
        self._reset_state()
        self.history.clear()

    def _blank_line(self, style: Style = DEFAULT_STYLE) -> list:
        if style[BG] is None:
            return [BLANK] * self.cols
        cell = (" ", (None, style[BG], False, False, False, False))
        return [cell] * self.cols

    def _erase_cell(self) -> tuple:
        """Erased cells keep the current background colour (like xterm)."""
        bg = self.cursor.style[BG]
        return BLANK if bg is None else (" ", (None, bg, False, False, False, False))

    # ------------------------------------------------------------------ queries
    def line(self, y: int) -> list:
        return self.lines[y]

    def text(self) -> str:
        """The visible screen as plain text (trailing blanks stripped)."""
        return "\n".join(self.line_text(row) for row in self.lines).rstrip("\n")

    @staticmethod
    def line_text(row: list) -> str:
        return "".join(ch for ch, _ in row).rstrip()

    # ------------------------------------------------------------------ input
    def feed(self, data: str) -> None:
        """Process text the shell wrote (already decoded from UTF-8)."""
        i, n = 0, len(data)
        while i < n:
            ch = data[i]
            if self._state == "ground":
                o = ord(ch)
                if o >= 0x20 and o != 0x7F:
                    # Fast path: a run of printable characters.
                    j = i + 1
                    while j < n:
                        oj = ord(data[j])
                        if oj < 0x20 or oj == 0x7F:
                            break
                        j += 1
                    for c in data[i:j]:
                        self._put(c)
                    i = j
                    continue
                self._control(ch)
            elif self._state == "escape":
                self._escape(ch)
            elif self._state == "csi":
                self._csi_char(ch)
            elif self._state == "osc":
                self._osc_char(ch)
            elif self._state == "osc_esc":
                # ESC inside OSC: ESC \ ends it, anything else aborts it
                self._state = "ground"
                if ch == "\\":
                    self._finish_osc()
                else:
                    self._finish_osc()
                    continue          # reprocess ch in ground state
            elif self._state == "string":          # DCS/SOS/PM/APC: ignored until ST
                if ch == "\x07":
                    self._state = "ground"
                elif ch == "\x1b":
                    self._state = "string_esc"
            elif self._state == "string_esc":
                self._state = "ground" if ch == "\\" else "string"
            elif self._state == "charset":
                if self._inter == "(":
                    self.cursor.charset_g0 = ch
                self._state = "ground"
            elif self._state == "hash":
                self._state = "ground"             # ESC # 8 (screen alignment) ignored
            i += 1
        self.dirty = True

    # ------------------------------------------------------------------ C0 controls
    def _control(self, ch: str) -> None:
        if ch == "\x1b":
            self._state = "escape"
        elif ch == "\r":
            self.cursor.x = 0
            self.cursor.wrap_pending = False
        elif ch in "\n\x0b\x0c":
            self._index()
        elif ch == "\x08":
            if self.cursor.wrap_pending:
                self.cursor.wrap_pending = False
            elif self.cursor.x > 0:
                self.cursor.x -= 1
        elif ch == "\t":
            self._tab(1)
        elif ch == "\x07":
            self.bell = True
        # SO/SI, NUL, ENQ and other C0 controls are ignored

    # ------------------------------------------------------------------ ESC
    def _escape(self, ch: str) -> None:
        self._state = "ground"
        if ch == "[":
            self._state, self._params, self._inter = "csi", "", ""
        elif ch == "]":
            self._state, self._osc = "osc", ""
        elif ch in "PX^_":
            self._state = "string"
        elif ch in "()*+":
            self._state, self._inter = "charset", ch
        elif ch == "#":
            self._state = "hash"
        elif ch == "7":
            self._save_cursor()
        elif ch == "8":
            self._restore_cursor()
        elif ch == "D":
            self._index()
        elif ch == "E":
            self.cursor.x = 0
            self._index()
        elif ch == "M":
            self._reverse_index()
        elif ch == "H":
            self.tabs.add(self.cursor.x)
        elif ch == "c":
            self.reset()
        # ESC = / ESC > (keypad modes) and others: ignored

    # ------------------------------------------------------------------ OSC
    def _osc_char(self, ch: str) -> None:
        if ch == "\x07":
            self._state = "ground"
            self._finish_osc()
        elif ch == "\x1b":
            self._state = "osc_esc"
        elif len(self._osc) < 4096:
            self._osc += ch

    def _finish_osc(self) -> None:
        code, _, text = self._osc.partition(";")
        if code in ("0", "2"):
            self.title = text

    # ------------------------------------------------------------------ CSI
    def _csi_char(self, ch: str) -> None:
        o = ord(ch)
        if 0x30 <= o <= 0x3F:            # parameter bytes: digits ; : < = > ?
            self._params += ch
        elif 0x20 <= o <= 0x2F:          # intermediate bytes
            self._inter += ch
        elif 0x40 <= o <= 0x7E:          # final byte
            self._state = "ground"
            self._csi(ch)
        elif ch == "\x1b":               # a broken sequence: start over
            self._state = "escape"
        elif ch in "\r\n\x08\t\x07":     # C0 controls are executed inside CSI
            self._control(ch)
        else:
            self._state = "ground"

    def _csi(self, final: str) -> None:
        raw = self._params
        private = raw[0] if raw[:1] in ("?", ">", "<", "=") else ""
        if private:
            raw = raw[1:]
        args = []
        for part in raw.replace(":", ";").split(";") if raw else []:
            try:
                args.append(int(part) if part else 0)
            except ValueError:
                return          # malformed: ignore the whole sequence
        p = args[0] if args else 0
        p1 = max(1, p)          # most commands treat 0 or missing as 1
        c = self.cursor

        if self._inter:
            return              # e.g. CSI SP q (cursor shape): ignored
        if private == "?":
            if final in "hl":
                for a in args:
                    self._set_private_mode(a, final == "h")
            return
        if private == ">":
            if final == "c":
                self.responses.append("\x1b[>0;10;1c")
            return
        if private:
            return

        if final == "m":
            self._sgr(args)
        elif final == "A":
            self._move_to(c.x, max(self._region_top_for(c.y), c.y - p1))
        elif final in "Be":
            self._move_to(c.x, min(self._region_bottom_for(c.y), c.y + p1))
        elif final in "Ca":
            self._move_to(c.x + p1, c.y)
        elif final == "D":
            self._move_to(c.x - p1, c.y)
        elif final == "E":
            self._move_to(0, min(self._region_bottom_for(c.y), c.y + p1))
        elif final == "F":
            self._move_to(0, max(self._region_top_for(c.y), c.y - p1))
        elif final in "G`":
            self._move_to(p1 - 1, c.y)
        elif final in "Hf":
            row = args[0] if args else 1
            col = args[1] if len(args) > 1 else 1
            row, col = max(1, row) - 1, max(1, col) - 1
            if c.origin:
                row = min(self.bottom, row + self.top)
            self._move_to(col, row)
        elif final == "d":
            row = p1 - 1
            if c.origin:
                row = min(self.bottom, row + self.top)
            self._move_to(c.x, row)
        elif final == "J":
            self._erase_display(p)
        elif final == "K":
            self._erase_line(p)
        elif final == "X":
            n = min(p1, self.cols - c.x)
            row = self.lines[c.y]
            row[c.x:c.x + n] = [self._erase_cell()] * n
            c.wrap_pending = False
        elif final == "@":
            self._insert_chars(p1)
        elif final == "P":
            self._delete_chars(p1)
        elif final == "L":
            self._insert_lines(p1)
        elif final == "M":
            self._delete_lines(p1)
        elif final == "S":
            self._scroll_up(p1)
        elif final == "T":
            self._scroll_down(p1)
        elif final == "I":
            self._tab(p1)
        elif final == "Z":
            self._tab(-p1)
        elif final == "b":
            for _ in range(min(p1, self.rows * self.cols)):
                self._put(self._last_char)
        elif final == "g":
            if p == 0:
                self.tabs.discard(c.x)
            elif p == 3:
                self.tabs.clear()
        elif final == "r":
            top = (args[0] if args else 1) or 1
            bottom = (args[1] if len(args) > 1 else self.rows) or self.rows
            top, bottom = top - 1, min(bottom, self.rows) - 1
            if top < bottom:
                self.top, self.bottom = top, bottom
                self._move_to(0, self.top if c.origin else 0)
        elif final == "s":
            self._save_cursor()
        elif final == "u":
            self._restore_cursor()
        elif final in "hl":
            for a in args:
                if a == 4:
                    self.insert_mode = final == "h"
        elif final == "n":
            if p == 5:
                self.responses.append("\x1b[0n")
            elif p == 6:
                row = c.y - self.top if c.origin else c.y
                self.responses.append(f"\x1b[{row + 1};{c.x + 1}R")
        elif final == "c":
            if p == 0:
                self.responses.append("\x1b[?62;22c")   # VT220 with ANSI colour
        # t (window ops), q, p and anything else: ignored

    def _set_private_mode(self, mode: int, on: bool) -> None:
        if mode == 1:
            self.app_cursor_keys = on
        elif mode == 6:
            self.cursor.origin = on
            self._move_to(0, self.top if on else 0)
        elif mode == 7:
            self.autowrap = on
            if not on:
                self.cursor.wrap_pending = False
        elif mode == 25:
            self.cursor_visible = on
        elif mode in (47, 1047, 1049):
            self._set_alt_screen(on, save_cursor=mode == 1049)
        elif mode == 2004:
            self.bracketed_paste = on
        # mouse modes (1000, 1002, 1006 ...), blinking (12) and others: ignored

    def _set_alt_screen(self, on: bool, save_cursor: bool) -> None:
        if on == self.alt_active:
            return
        if on:
            self._main_saved = (self.lines, self.wrapped,
                                Cursor(**vars(self.cursor)) if save_cursor else None)
            self.lines = [self._blank_line() for _ in range(self.rows)]
            self.wrapped = [False] * self.rows
            self.alt_active = True
        else:
            lines, wrapped, cur = self._main_saved
            self.lines, self.wrapped = lines, wrapped
            if cur is not None:
                self.cursor = cur
            self.alt_active = False
            self._main_saved = None
        self.top, self.bottom = 0, self.rows - 1

    # ------------------------------------------------------------------ SGR
    def _sgr(self, args: list[int]) -> None:
        fg, bg, bold, italic, underline, reverse = self.cursor.style
        if not args:
            args = [0]
        i = 0
        while i < len(args):
            a = args[i]
            if a == 0:
                fg, bg, bold, italic, underline, reverse = DEFAULT_STYLE
            elif a == 1:
                bold = True
            elif a == 3:
                italic = True
            elif a == 4:
                underline = True
            elif a == 7:
                reverse = True
            elif a in (21, 22):
                bold = False
            elif a == 23:
                italic = False
            elif a == 24:
                underline = False
            elif a == 27:
                reverse = False
            elif 30 <= a <= 37:
                fg = a - 30
            elif a == 39:
                fg = None
            elif 40 <= a <= 47:
                bg = a - 40
            elif a == 49:
                bg = None
            elif 90 <= a <= 97:
                fg = a - 90 + 8
            elif 100 <= a <= 107:
                bg = a - 100 + 8
            elif a in (38, 48):
                color, used = _extended_color(args[i + 1:])
                if color is not False:
                    if a == 38:
                        fg = color
                    else:
                        bg = color
                i += used
            # 2 (faint), 5 (blink), 8 (hidden), 9 (strike) and others: ignored
            i += 1
        self.cursor.style = (fg, bg, bold, italic, underline, reverse)

    # ------------------------------------------------------------------ writing
    def _put(self, ch: str) -> None:
        c = self.cursor
        if c.charset_g0 == "0":
            ch = _DEC_GRAPHICS.get(ch, ch)
        w = char_width(ch)
        if w == 0:
            # combining mark: attach to the previous cell
            x = c.x if c.wrap_pending else c.x - 1
            if 0 <= x < self.cols:
                row = self.lines[c.y]
                if row[x][0] == WIDE_TAIL and x > 0:
                    x -= 1
                row[x] = (row[x][0] + ch, row[x][1])
            return
        if c.wrap_pending or (w == 2 and c.x == self.cols - 1):
            if not self.autowrap:
                return            # a wide character cannot fit in the last column
            self.wrapped[c.y] = True
            c.x = 0
            self._index()
            c.wrap_pending = False
        if w == 2 and self.cols < 2:
            return
        row = self.lines[c.y]
        if self.insert_mode:
            row[c.x:c.x] = [self._erase_cell()] * w
            del row[self.cols:]
        self._clear_wide_neighbours(row, c.x, w)
        row[c.x] = (ch, c.style)
        if w == 2:
            row[c.x + 1] = (WIDE_TAIL, c.style)
        self._last_char = ch
        if c.x + w >= self.cols:
            c.x = self.cols - 1
            if self.autowrap:
                c.wrap_pending = True
        else:
            c.x += w

    def _clear_wide_neighbours(self, row: list, x: int, w: int) -> None:
        """Overwriting half of a wide character blanks its other half."""
        if row[x][0] == WIDE_TAIL and x > 0:
            row[x - 1] = BLANK
        end = x + w
        if end < self.cols and row[end][0] == WIDE_TAIL:
            row[end] = BLANK

    # ------------------------------------------------------------------ movement
    def _region_top_for(self, y: int) -> int:
        return self.top if self.top <= y <= self.bottom else 0

    def _region_bottom_for(self, y: int) -> int:
        return self.bottom if self.top <= y <= self.bottom else self.rows - 1

    def _move_to(self, x: int, y: int) -> None:
        c = self.cursor
        c.x = min(max(0, x), self.cols - 1)
        c.y = min(max(0, y), self.rows - 1)
        c.wrap_pending = False

    def _tab(self, n: int) -> None:
        c = self.cursor
        c.wrap_pending = False
        for _ in range(abs(n)):
            if n > 0:
                stops = [t for t in self.tabs if t > c.x]
                c.x = min(stops) if stops else self.cols - 1
            else:
                stops = [t for t in self.tabs if t < c.x]
                c.x = max(stops) if stops else 0

    def _index(self) -> None:
        """Line feed: move down, scrolling the region at its bottom."""
        c = self.cursor
        c.wrap_pending = False
        if c.y == self.bottom:
            self._scroll_up(1)
        elif c.y < self.rows - 1:
            c.y += 1

    def _reverse_index(self) -> None:
        c = self.cursor
        c.wrap_pending = False
        if c.y == self.top:
            self._scroll_down(1)
        elif c.y > 0:
            c.y -= 1

    def _save_cursor(self) -> None:
        self.saved = Cursor(**vars(self.cursor))

    def _restore_cursor(self) -> None:
        if self.saved is None:
            self._move_to(0, 0)
            self.cursor.style = DEFAULT_STYLE
            return
        self.cursor = Cursor(**vars(self.saved))
        self.cursor.x = min(self.cursor.x, self.cols - 1)
        self.cursor.y = min(self.cursor.y, self.rows - 1)

    # ------------------------------------------------------------------ scrolling
    def _scroll_up(self, n: int) -> None:
        top, bottom = self.top, self.bottom
        n = min(n, bottom - top + 1)
        for _ in range(n):
            line = self.lines.pop(top)
            wrapped = self.wrapped.pop(top)
            if top == 0 and not self.alt_active:
                self.history.append((line, wrapped))
                self.scrolled += 1
            self.lines.insert(bottom, self._blank_line(self.cursor.style))
            self.wrapped.insert(bottom, False)

    def _scroll_down(self, n: int) -> None:
        top, bottom = self.top, self.bottom
        n = min(n, bottom - top + 1)
        for _ in range(n):
            self.lines.pop(bottom)
            self.wrapped.pop(bottom)
            self.lines.insert(top, self._blank_line(self.cursor.style))
            self.wrapped.insert(top, False)

    def _insert_lines(self, n: int) -> None:
        c = self.cursor
        if not self.top <= c.y <= self.bottom:
            return
        saved_top, self.top = self.top, c.y
        self._scroll_down(n)
        self.top = saved_top
        c.x, c.wrap_pending = 0, False

    def _delete_lines(self, n: int) -> None:
        c = self.cursor
        if not self.top <= c.y <= self.bottom:
            return
        saved_top, self.top = self.top, c.y
        # deleted lines never go to the history
        alt, self.alt_active = self.alt_active, True
        self._scroll_up(n)
        self.alt_active = alt
        self.top = saved_top
        c.x, c.wrap_pending = 0, False

    def _insert_chars(self, n: int) -> None:
        c = self.cursor
        row = self.lines[c.y]
        n = min(n, self.cols - c.x)
        row[c.x:c.x] = [self._erase_cell()] * n
        del row[self.cols:]
        c.wrap_pending = False

    def _delete_chars(self, n: int) -> None:
        c = self.cursor
        row = self.lines[c.y]
        n = min(n, self.cols - c.x)
        del row[c.x:c.x + n]
        row.extend([self._erase_cell()] * n)
        c.wrap_pending = False

    # ------------------------------------------------------------------ erasing
    def _erase_display(self, mode: int) -> None:
        c = self.cursor
        if mode == 0:
            self._erase_line(0)
            for y in range(c.y + 1, self.rows):
                self.lines[y] = self._blank_line(c.style)
                self.wrapped[y] = False
        elif mode == 1:
            self._erase_line(1)
            for y in range(c.y):
                self.lines[y] = self._blank_line(c.style)
                self.wrapped[y] = False
        elif mode == 2:
            self.lines = [self._blank_line(c.style) for _ in range(self.rows)]
            self.wrapped = [False] * self.rows
        elif mode == 3:
            self.history.clear()
        c.wrap_pending = False

    def _erase_line(self, mode: int) -> None:
        c = self.cursor
        row = self.lines[c.y]
        cell = self._erase_cell()
        if mode == 0:
            row[c.x:] = [cell] * (self.cols - c.x)
            self.wrapped[c.y] = False
        elif mode == 1:
            row[:c.x + 1] = [cell] * (c.x + 1)
        elif mode == 2:
            self.lines[c.y] = [cell] * self.cols
            self.wrapped[c.y] = False
        c.wrap_pending = False

    # ------------------------------------------------------------------ resizing
    def resize(self, rows: int, cols: int) -> None:
        """Change the grid size. Lines are cut or padded, not re-wrapped."""
        rows, cols = max(1, rows), max(1, cols)
        if (rows, cols) == (self.rows, self.cols):
            return
        c = self.cursor

        def fit(line: list) -> list:
            if len(line) >= cols:
                line = line[:cols]
                if line and line[-1][0] != WIDE_TAIL and char_width(line[-1][0][:1] or " ") == 2:
                    line[-1] = BLANK      # a wide character cut in half
                return line
            return line + [BLANK] * (cols - len(line))

        def fit_rows(lines: list, wrapped: list, cur_y: int, keep_history: bool):
            lines = [fit(ln) for ln in lines]
            if rows < len(lines):
                # drop blank lines below the cursor first, then push the top away
                while len(lines) > rows and len(lines) - 1 > cur_y \
                        and not self.line_text(lines[-1]):
                    lines.pop()
                    wrapped.pop()
                while len(lines) > rows:
                    line, w = lines.pop(0), wrapped.pop(0)
                    if keep_history:
                        self.history.append((line, w))
                    cur_y -= 1
            else:
                while len(lines) < rows:
                    lines.append([BLANK] * cols)
                    wrapped.append(False)
            return lines, wrapped, max(0, cur_y)

        self.cols = cols
        self.lines, self.wrapped, c.y = fit_rows(self.lines, list(self.wrapped), c.y,
                                                 not self.alt_active)
        if self._main_saved is not None:
            lines, wrapped, cur = self._main_saved
            cy = cur.y if cur else 0
            lines, wrapped, cy = fit_rows(lines, list(wrapped), cy, True)
            if cur is not None:
                cur.y, cur.x = min(cy, rows - 1), min(cur.x, cols - 1)
            self._main_saved = (lines, wrapped, cur)
        self.history = deque(((fit(ln), w) for ln, w in self.history),
                             maxlen=self.history.maxlen)
        self.rows = rows
        self.top, self.bottom = 0, rows - 1
        self.tabs = set(range(8, cols, 8))
        c.x, c.y = min(c.x, cols - 1), min(c.y, rows - 1)
        c.wrap_pending = False
        self.dirty = True


def _extended_color(rest: list[int]):
    """Parse the tail of SGR 38/48. Returns (colour or False, parameters used)."""
    if not rest:
        return False, 0
    if rest[0] == 5 and len(rest) >= 2:
        return max(0, min(255, rest[1])), 2
    if rest[0] == 2 and len(rest) >= 4:
        r, g, b = (max(0, min(255, v)) for v in rest[1:4])
        return (r, g, b), 4
    return False, len(rest)


def xterm_256(index: int) -> tuple[int, int, int]:
    """RGB of xterm palette entries 16..255 (the 6x6x6 cube and the grey ramp)."""
    if index >= 232:
        v = 8 + (index - 232) * 10
        return v, v, v
    index -= 16
    levels = (0, 95, 135, 175, 215, 255)
    return levels[index // 36], levels[(index // 6) % 6], levels[index % 6]
