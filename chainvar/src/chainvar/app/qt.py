"""Qt imports in one place: PyQt5 (tested), PyQt6 as a fallback.

The app's code uses fully scoped enums (Qt.AlignmentFlag.AlignLeft), which
both bindings accept, and the names exported here for what differs.
"""

from __future__ import annotations

try:
    from PyQt5 import QtCore, QtGui, QtWidgets
    API = "PyQt5"
except ImportError:          # pragma: no cover - not installed on the test machine
    from PyQt6 import QtCore, QtGui, QtWidgets
    API = "PyQt6"

Qt = QtCore.Qt
Signal = QtCore.pyqtSignal
QAction = getattr(QtWidgets, "QAction", None) or QtGui.QAction
QT_VERSION = QtCore.QT_VERSION_STR


def event_pos(event) -> QtCore.QPoint:
    """Mouse/wheel event position in widget coordinates, for both bindings."""
    if hasattr(event, "position"):
        return event.position().toPoint()
    return event.pos()
