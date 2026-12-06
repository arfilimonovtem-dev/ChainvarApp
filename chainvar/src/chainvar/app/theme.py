"""Colours of the app: yellow, white and light grey.

VMD's own windows keep VMD's look (they are VMD's, merely embedded).
"""

from __future__ import annotations

YELLOW = "#FFD84D"         # pane headers, menu bar
YELLOW_LIGHT = "#FFF3C4"   # hover
YELLOW_SELECT = "#FFE98A"  # selected rows, menu items, terminal selection
YELLOW_DARK = "#C9A100"    # borders of focused things
WHITE = "#FFFFFF"
GRAY_BG = "#F2F2F2"        # window background
GRAY_LINE = "#D6D6D6"      # borders
GRAY_HEADER = "#EDEDED"    # table header
TEXT = "#2B2B2B"
MUTED = "#6B6B6B"
LOF_ROW = "#F8D7DA"        # same pink as the stand-alone table window
SYNONYMOUS_TEXT = "#8A8A8A"

# Terminal: dark text on white. The 16 ANSI colours are darkened where the
# usual ones are unreadable on white (yellow, white, bright cyan).
TERMINAL_FG = "#1E1E1E"
TERMINAL_BG = WHITE
TERMINAL_CURSOR = "#2B2B2B"
TERMINAL_PALETTE = [
    "#000000", "#C4291C", "#2C8A2F", "#9A7B00", "#1F4FB0", "#A1309E", "#137D86", "#7A7A7A",
    "#5E5E5E", "#E0453A", "#3FA545", "#B58F00", "#3C6FE0", "#C14FC0", "#1B9AA6", "#4A4A4A",
]

STYLESHEET = f"""
QMainWindow, QDialog {{ background: {GRAY_BG}; }}
QWidget {{ color: {TEXT}; }}
QMenuBar {{ background: {YELLOW}; padding: 2px; }}
QMenuBar::item {{ background: transparent; padding: 4px 10px; border-radius: 4px; }}
QMenuBar::item:selected {{ background: {YELLOW_SELECT}; }}
QMenu {{ background: {WHITE}; border: 1px solid {GRAY_LINE}; padding: 4px; }}
QMenu::item {{ padding: 5px 24px 5px 20px; border-radius: 3px; }}
QMenu::item:selected {{ background: {YELLOW_SELECT}; color: {TEXT}; }}
QMenu::item:disabled {{ color: {MUTED}; }}
QMenu::separator {{ height: 1px; background: {GRAY_LINE}; margin: 4px 8px; }}
QStatusBar {{ background: {GRAY_BG}; color: {MUTED}; border-top: 1px solid {GRAY_LINE}; }}
QStatusBar QLabel {{ color: {MUTED}; padding: 0 6px; }}
QSplitter::handle {{ background: {GRAY_BG}; }}
QSplitter::handle:hover {{ background: {YELLOW}; }}
QFrame#Pane {{ background: {WHITE}; border: 1px solid {GRAY_LINE}; border-radius: 6px; }}
QWidget#PaneHeader {{ background: {YELLOW}; border-top-left-radius: 5px;
                      border-top-right-radius: 5px; border-bottom: 1px solid {YELLOW_DARK}; }}
QLabel#PaneTitle {{ font-weight: bold; background: transparent; }}
QLabel#PaneSubtitle {{ color: #5A4A00; background: transparent; }}
QWidget#PaneBody {{ background: {WHITE}; border-bottom-left-radius: 5px;
                    border-bottom-right-radius: 5px; }}
QLabel#Placeholder {{ color: {MUTED}; font-size: 11pt; background: transparent; }}
QLabel#TableSummary {{ font-weight: bold; }}
QLabel#TablePath {{ color: {MUTED}; }}
QPushButton, QToolButton {{ background: {WHITE}; border: 1px solid #CFCFCF; border-radius: 4px;
                            padding: 3px 10px; }}
QPushButton:hover, QToolButton:hover {{ background: {YELLOW_LIGHT}; border-color: {YELLOW_DARK}; }}
QPushButton:pressed, QToolButton:pressed {{ background: {YELLOW_SELECT}; }}
QPushButton:default {{ border-color: {YELLOW_DARK}; }}
QWidget#PaneHeader QToolButton {{ background: transparent; border: 1px solid transparent;
                                  padding: 1px 6px; }}
QWidget#PaneHeader QToolButton:hover {{ background: {YELLOW_LIGHT}; border-color: {YELLOW_DARK}; }}
QComboBox {{ background: {WHITE}; border: 1px solid #CFCFCF; border-radius: 4px;
             padding: 2px 8px; min-height: 20px; }}
QComboBox:hover {{ border-color: {YELLOW_DARK}; }}
QComboBox QAbstractItemView {{ background: {WHITE}; selection-background-color: {YELLOW_SELECT};
                               selection-color: {TEXT}; border: 1px solid {GRAY_LINE}; }}
QWidget#PaneHeader QComboBox {{ min-width: 160px; }}
QLineEdit {{ background: {WHITE}; border: 1px solid #CFCFCF; border-radius: 4px; padding: 3px; }}
QLineEdit:focus {{ border-color: {YELLOW_DARK}; }}
QTableView {{ background: {WHITE}; alternate-background-color: #FAFAFA; gridline-color: #EEEEEE;
              selection-background-color: {YELLOW_SELECT}; selection-color: {TEXT};
              border: none; }}
QHeaderView::section {{ background: {GRAY_HEADER}; border: none;
                        border-right: 1px solid {GRAY_LINE}; border-bottom: 1px solid {GRAY_LINE};
                        padding: 4px 6px; font-weight: bold; }}
QScrollBar:vertical {{ background: #F7F7F7; width: 12px; margin: 0; }}
QScrollBar:horizontal {{ background: #F7F7F7; height: 12px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #CDCDCD; border-radius: 5px; min-height: 28px;
                               margin: 2px; }}
QScrollBar::handle:horizontal {{ background: #CDCDCD; border-radius: 5px; min-width: 28px;
                                 margin: 2px; }}
QScrollBar::handle:hover {{ background: {YELLOW_DARK}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QToolTip {{ background: {WHITE}; color: {TEXT}; border: 1px solid {YELLOW_DARK}; }}
"""


def apply(app) -> None:
    """Fusion style (looks the same on every desktop) plus our colours."""
    from chainvar.app.qt import QtGui

    app.setStyle("Fusion")
    pal = app.palette()
    roles = QtGui.QPalette.ColorRole
    for role, colour in ((roles.Window, GRAY_BG), (roles.Base, WHITE),
                         (roles.AlternateBase, "#FAFAFA"), (roles.Button, WHITE),
                         (roles.Highlight, YELLOW_SELECT), (roles.HighlightedText, TEXT),
                         (roles.Text, TEXT), (roles.WindowText, TEXT),
                         (roles.ButtonText, TEXT), (roles.ToolTipBase, WHITE),
                         (roles.ToolTipText, TEXT)):
        pal.setColor(role, QtGui.QColor(colour))
    app.setPalette(pal)
    app.setStyleSheet(STYLESHEET)
