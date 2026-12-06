"""The app's mutation-table pane: mutation_table.tsv as a sortable, filterable table.

Clicking a row highlights that residue in VMD (yellow); double-clicking also
centres the view on it.
"""

from __future__ import annotations

import csv
from pathlib import Path

from chainvar.app import theme
from chainvar.app.qt import Qt, QtCore, QtGui, QtWidgets, Signal
from chainvar.view import _sort_key

TYPE_FILTERS = ["All types", "missense", "LoF", "synonymous"]

# Column titles on screen (the file keeps its own names; hover a title to see it).
COLUMN_TITLES = {
    "chain": ("Chain", "chain: author chain id in the PDB entry"),
    "residue": ("Residue", "residue: author residue number in the PDB entry"),
    "uniprot_pos": ("UniProt", "uniprot_pos: position in the UniProt sequence"),
    "original": ("From", "original: amino acid in the reference sequence"),
    "mutated": ("To", "mutated: amino acid after the variant (Ter = stop, fs = frameshift)"),
    "type": ("Type", "type: missense, synonymous or LoF (predicted loss of function)"),
    "n_gnomad_variants": ("Variants", "n_gnomad_variants: gnomAD variants giving this change"),
}


def read_table(path: Path) -> tuple[list[str], list[list[str]]]:
    with open(path, newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = next(reader, [])
        rows = [r for r in reader if r]
    return header, rows


def type_key(value: str) -> str:
    """'LoF (stop gained, low confidence)' -> 'LoF'."""
    return "LoF" if value.startswith("LoF") else value


def summarize(header: list[str], rows: list[list[str]]) -> str:
    if "type" not in header:
        return f"{len(rows)} protein changes"
    col = header.index("type")
    counts: dict[str, int] = {}
    for r in rows:
        k = type_key(r[col])
        counts[k] = counts.get(k, 0) + 1
    order = {"missense": 0, "LoF": 1, "synonymous": 2}
    parts = [f"{n} {t}" for t, n in sorted(counts.items(), key=lambda kv: order.get(kv[0], 9))]
    return f"{len(rows)} protein changes" + (": " + ", ".join(parts) if parts else "")


class _Proxy(QtCore.QSortFilterProxyModel):
    """Numeric-aware sorting ('52A' after '52', '100' after '99') and the type filter."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.type_column = -1
        self.type_filter = ""

    def lessThan(self, left, right) -> bool:  # noqa: N802
        a = left.data(Qt.ItemDataRole.DisplayRole) or ""
        b = right.data(Qt.ItemDataRole.DisplayRole) or ""
        return _sort_key(a) < _sort_key(b)

    def filterAcceptsRow(self, row: int, parent) -> bool:  # noqa: N802
        if not self.type_filter or self.type_column < 0:
            return True
        idx = self.sourceModel().index(row, self.type_column, parent)
        return type_key(idx.data(Qt.ItemDataRole.DisplayRole) or "") == self.type_filter


class MutationTable(QtWidgets.QWidget):
    residueClicked = Signal(str, str, bool)    # chain, residue label, centre the view?

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.path: Path | None = None
        self.header: list[str] = []
        self.rows: list[list[str]] = []

        self.summary = QtWidgets.QLabel(objectName="TableSummary")
        self.location = QtWidgets.QLabel(objectName="TablePath")
        self.location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.filter = QtWidgets.QComboBox()
        self.filter.addItems(TYPE_FILTERS)
        self.filter.setToolTip("Show only one variant type")
        self.filter.currentIndexChanged.connect(self._apply_filter)

        top = QtWidgets.QHBoxLayout()
        text = QtWidgets.QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(self.summary)
        text.addWidget(self.location)
        top.addLayout(text, 1)
        top.addWidget(self.filter, 0, Qt.AlignmentFlag.AlignTop)

        self.model = QtGui.QStandardItemModel(self)
        self.proxy = _Proxy(self)
        self.proxy.setSourceModel(self.model)
        self.view = QtWidgets.QTableView()
        self.view.setModel(self.proxy)
        self.view.setSortingEnabled(True)
        self.view.setAlternatingRowColors(True)
        self.view.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.view.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.view.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.view.verticalHeader().setVisible(False)
        self.view.verticalHeader().setDefaultSectionSize(24)
        self.view.horizontalHeader().setStretchLastSection(True)
        self.view.horizontalHeader().setHighlightSections(False)
        self.view.setToolTip("Click a row to highlight the residue in VMD (yellow); "
                             "double-click to also centre the view on it")
        self.view.clicked.connect(lambda idx: self._emit(idx, False))
        self.view.doubleClicked.connect(lambda idx: self._emit(idx, True))
        self.view.selectionModel().currentRowChanged.connect(
            lambda cur, _prev: self._emit(cur, False))

        self.placeholder = QtWidgets.QLabel(
            "No results yet.\n\nRun chainvar in the terminal, for example\n"
            "chainvar run --pdb 7KI0 --chain R --partners P --pass-only\n\n"
            "or use File > Open results folder.\nThe table and the structure appear here.",
            objectName="Placeholder")
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setWordWrap(True)

        self.stack = QtWidgets.QStackedWidget()
        content = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(content)
        lay.setContentsMargins(8, 6, 8, 8)
        lay.addLayout(top)
        lay.addWidget(self.view, 1)
        self.stack.addWidget(self.placeholder)
        self.stack.addWidget(content)
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.stack)
        self._last_emitted = None

    # ------------------------------------------------------------------ data
    def load(self, path: Path) -> None:
        header, rows = read_table(path)
        self.path, self.header, self.rows = Path(path), header, rows
        self.model.clear()
        self.model.setHorizontalHeaderLabels([COLUMN_TITLES.get(h, (h, h))[0] for h in header])
        for col, h in enumerate(header):
            self.model.horizontalHeaderItem(col).setToolTip(COLUMN_TITLES.get(h, (h, h))[1])
        type_col = header.index("type") if "type" in header else -1
        lof_bg = QtGui.QBrush(QtGui.QColor(theme.LOF_ROW))
        syn_fg = QtGui.QBrush(QtGui.QColor(theme.SYNONYMOUS_TEXT))
        for r in rows:
            items = []
            kind = type_key(r[type_col]) if type_col >= 0 else ""
            for value in r:
                it = QtGui.QStandardItem(value)
                if kind == "LoF":
                    it.setBackground(lof_bg)
                elif kind == "synonymous":
                    it.setForeground(syn_fg)
                items.append(it)
            self.model.appendRow(items)
        self.proxy.type_column = type_col
        self.view.sortByColumn(-1, Qt.SortOrder.AscendingOrder)   # keep the file's order
        self.view.resizeColumnsToContents()
        for col in range(len(header)):
            self.view.setColumnWidth(col, self.view.columnWidth(col) + 14)
        self.summary.setText(summarize(header, rows))
        self.location.setText(str(Path(path).resolve()))
        self.location.setToolTip(str(Path(path).resolve()))
        self.filter.setCurrentIndex(0)
        self._apply_filter()
        self._last_emitted = None
        self.stack.setCurrentIndex(1)

    def clear(self) -> None:
        self.path, self.header, self.rows = None, [], []
        self.model.clear()
        self.stack.setCurrentIndex(0)

    def _apply_filter(self) -> None:
        choice = self.filter.currentText()
        self.proxy.type_filter = "" if choice == TYPE_FILTERS[0] else choice
        self.proxy.invalidateFilter()

    def visible_rows(self) -> list[list[str]]:
        out = []
        for r in range(self.proxy.rowCount()):
            out.append([self.proxy.index(r, c).data() for c in range(self.proxy.columnCount())])
        return out

    def _emit(self, index, center: bool) -> None:
        if not index.isValid() or "chain" not in self.header or "residue" not in self.header:
            return
        row = index.row()
        chain = self.proxy.index(row, self.header.index("chain")).data()
        residue = self.proxy.index(row, self.header.index("residue")).data()
        key = (chain, residue, center)
        if key == self._last_emitted and not center:
            return                    # click after keyboard selection of the same row
        self._last_emitted = key
        self.residueClicked.emit(chain, residue, center)
