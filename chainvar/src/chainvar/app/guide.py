"""The user guide window (Help > User guide): user_guide.txt, read-only, with search.

The guide is a plain text file shipped inside the package, so it can also be
read without the app (any text editor, `less`). This window shows it in a
fixed-width font, with a list of its sections and a search box.
"""

from __future__ import annotations

import re
from pathlib import Path

from chainvar.app.qt import QtCore, QtGui, QtWidgets
from chainvar.app.terminal import TerminalWidget

# PyQt5 has QShortcut in QtWidgets, PyQt6 in QtGui
QShortcut = getattr(QtWidgets, "QShortcut", None) or QtGui.QShortcut
GUIDE_PATH = Path(__file__).with_name("user_guide.txt")

# a numbered section heading, underlined with "=":   "7. THE MUTATION TABLE PANE"
_SECTION_RE = re.compile(r"^(\d+)\. ([A-Z].*)\n=+$", re.MULTILINE)
NOT_FOUND_TINT = "#F8D7DA"


def _readable(title: str) -> str:
    words = [w if "VMD" in w else w.lower() for w in title.split()]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def sections(text: str) -> list[tuple[str, int]]:
    """(title, line number) of each numbered section, e.g. ('7. The mutation table pane', 230)."""
    return [(f"{m.group(1)}. {_readable(m.group(2))}", text.count("\n", 0, m.start()))
            for m in _SECTION_RE.finditer(text)]


class GuideWindow(QtWidgets.QDialog):
    def __init__(self, path: Path = GUIDE_PATH, parent=None) -> None:
        super().__init__(parent)
        self.path = Path(path)
        self.setWindowTitle("User guide")   # Qt adds " — chainvar"
        self.setWindowFlag(QtCore.Qt.WindowType.WindowMinMaxButtonsHint, True)
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            text = f"The user guide could not be read:\n{self.path}\n({exc})\n"

        self.view = QtWidgets.QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        font = TerminalWidget.monospace_font()
        font.setPointSize(10)
        self.view.setFont(font)
        self.view.setPlainText(text)

        self.sections_box = QtWidgets.QComboBox()
        self.sections_box.setToolTip("Jump to a section of the guide")
        self.sections_box.addItem("Go to section...", -1)
        for title, line in sections(text):
            self.sections_box.addItem(title, line)
        self.sections_box.activated.connect(self._section_chosen)

        self.find_edit = QtWidgets.QLineEdit()
        self.find_edit.setPlaceholderText("Find in the guide (Ctrl+F)")
        self.find_edit.setClearButtonEnabled(True)
        self.find_edit.returnPressed.connect(self.find_next)
        self.find_edit.textChanged.connect(lambda _: self.find_edit.setStyleSheet(""))

        find_button = self._button("Find next", self.find_next, "Next match (Enter or F3)")
        open_button = self._button("Open as text file", self.open_externally,
                                   f"Open {self.path.name} in your text editor")
        close_button = self._button("Close", self.close)

        bar = QtWidgets.QHBoxLayout()
        bar.addWidget(self.sections_box)
        bar.addWidget(self.find_edit, 1)
        bar.addWidget(find_button)
        bottom = QtWidgets.QHBoxLayout()
        location = QtWidgets.QLabel(str(self.path))
        location.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        location.setStyleSheet("color: #666666;")
        bottom.addWidget(location, 1)
        bottom.addWidget(open_button)
        bottom.addWidget(close_button)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(bar)
        lay.addWidget(self.view, 1)
        lay.addLayout(bottom)

        QShortcut(QtGui.QKeySequence(QtGui.QKeySequence.StandardKey.Find), self,
                  activated=self._focus_find)
        QShortcut(QtGui.QKeySequence(QtGui.QKeySequence.StandardKey.FindNext), self,
                  activated=self.find_next)

        width = QtGui.QFontMetrics(font).horizontalAdvance("M" * 82) + 60
        self.resize(max(width, 640), 780)

    def _button(self, text: str, slot, tip: str = "") -> QtWidgets.QPushButton:
        b = QtWidgets.QPushButton(text)
        b.setAutoDefault(False)          # Enter in the search box must not press a button
        b.setDefault(False)
        b.setToolTip(tip)
        b.clicked.connect(slot)
        return b

    def _focus_find(self) -> None:
        self.find_edit.setFocus()
        self.find_edit.selectAll()

    def _section_chosen(self, index: int) -> None:
        line = self.sections_box.itemData(index)
        if line is not None and line >= 0:
            self.go_to_line(line)
        self.sections_box.setCurrentIndex(0)

    def go_to_line(self, line: int) -> None:
        """Scroll so that `line` is the first visible line, and put the cursor there."""
        block = self.view.document().findBlockByNumber(line)
        self.view.setTextCursor(QtGui.QTextCursor(block))
        self.view.verticalScrollBar().setValue(line)   # QPlainTextEdit scrolls by lines

    def find_next(self) -> bool:
        needle = self.find_edit.text()
        if not needle:
            return False
        found = self.view.find(needle)
        if not found:                       # wrap around to the start
            cursor = self.view.textCursor()
            cursor.movePosition(QtGui.QTextCursor.MoveOperation.Start)
            self.view.setTextCursor(cursor)
            found = self.view.find(needle)
        self.find_edit.setStyleSheet("" if found else f"background: {NOT_FOUND_TINT};")
        return found

    def open_externally(self) -> None:
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(self.path)))
