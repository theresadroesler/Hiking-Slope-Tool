"""
Editor for the slope classes: limits in percent and a color per class.

Embedded in hiking_slope_tool_dockwidget.py (there: from .class_editor import SlopeClassEditor)

Note: could also have been built visually in Qt Designer first, but this is leaner

How it works: each row has an upper limit ("to"); the lower limit comes from
the row before. The limits are signed (negative = downhill). The first class
is open downwards, the last one upwards ("and more"). This way there are never gaps or
overlaps.
"""

from qgis.gui import QgsColorButton, QgsDoubleSpinBox
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .slope_style import DEFAULT_ROWS

MIN_CLASSES = 2


def _fmt(v):
    return f"{v:g}".replace(".", ",")


class SlopeClassEditor(QWidget):
    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._building = False

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["from %", "to %", "Color"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.Stretch)

        self.add_btn = QPushButton("+ Class")
        self.add_btn.setToolTip("Insert a new class before the last (open-ended) class")
        self.del_btn = QPushButton("− Class")
        self.del_btn.setToolTip("Remove selected class")
        self.reset_btn = QPushButton("Predefined")
        self.reset_btn.setToolTip("Restore predefined classes")
        self.add_btn.clicked.connect(self._add_row)
        self.del_btn.clicked.connect(self._remove_row)
        self.reset_btn.clicked.connect(lambda: self.set_rows(DEFAULT_ROWS, emit=True))

        btns = QHBoxLayout()
        btns.addWidget(self.add_btn)
        btns.addWidget(self.del_btn)
        btns.addStretch(1)
        btns.addWidget(self.reset_btn)

        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #c0392b;")
        self.error.hide()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.table)
        lay.addLayout(btns)
        lay.addWidget(self.error)

        self.set_rows(DEFAULT_ROWS) # takes the DEFAULT classes + colors defined in slope_style

    # ------------------------------------------------------------------ Data
    def rows(self):
        """[(upper_limit or None, '#rrggbb'), ...]"""
        out = []
        n = self.table.rowCount()
        for r in range(n):
            spin = self.table.cellWidget(r, 1)
            upper = None if r == n - 1 else float(spin.value())
            color = self.table.cellWidget(r, 2).color().name()
            out.append((upper, color))
        return out

    def set_rows(self, rows, emit=False):
        self._building = True
        self.table.setRowCount(0)
        for upper, color in rows:
            self._insert_row(self.table.rowCount(), upper, color)
        self._building = False
        self._refresh()
        if emit:
            self.changed.emit()

    def validate(self):
        """Error text or None."""
        rows = self.rows()
        prev = None
        for i, (upper, _) in enumerate(rows[:-1]):
            if prev is not None and upper <= prev:
                return (f"Class {i + 1}: must be greater than {_fmt(prev)} %.")
            prev = upper
        return None

    # ------------------------------------------------------------------ Table
    def _insert_row(self, r, upper, color):
        self.table.insertRow(r)
        von = QTableWidgetItem()
        von.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.table.setItem(r, 0, von)

        spin = QgsDoubleSpinBox()
        spin.setRange(-500.0, 500.0)
        spin.setDecimals(1)
        spin.setSingleStep(1.0)
        spin.setSuffix(" %")
        spin.setShowClearButton(False)
        spin.setKeyboardTracking(False)
        if upper is not None:
            spin.setValue(float(upper))
        spin.valueChanged.connect(self._on_edit)
        self.table.setCellWidget(r, 1, spin)

        btn = QgsColorButton()
        btn.setAllowOpacity(False)
        btn.setColorDialogTitle("Color of the slope class")
        btn.setColor(QColor(color))
        btn.colorChanged.connect(self._on_edit)
        self.table.setCellWidget(r, 2, btn)

    def _refresh(self):
        """Update the 'from' column, the open last class and the buttons."""
        n = self.table.rowCount()
        prev = None      # first class: open downwards
        for r in range(n):
            spin = self.table.cellWidget(r, 1)
            last = r == n - 1
            spin.setEnabled(not last)
            spin.setSpecialValueText("")
            if last:
                spin.setToolTip("Last class: everything above")
            self.table.item(r, 0).setText("−∞" if prev is None else _fmt(prev))
            if not last:
                prev = spin.value()
        # last row: show "≥ limit" instead of a number
        if n:
            last_spin = self.table.cellWidget(n - 1, 1)
            if n > 1:
                prev_val = self.table.cellWidget(n - 2, 1).value()
                text = f"≥ {prev_val:g} %"      # :g shows 12.0 as 12
            else:
                text = "all"
            last_spin.blockSignals(True)
            last_spin.setMinimum(-500.0)
            last_spin.setSpecialValueText(text)
            last_spin.setValue(-500.0)
            last_spin.blockSignals(False)

        err = self.validate()
        self.error.setText(err or "")
        self.error.setVisible(bool(err))
        self.table.setFixedHeight(self.table.horizontalHeader().height()
                                  + sum(self.table.rowHeight(r) for r in range(n)) + 4)

    def _on_edit(self, *_):
        if self._building:
            return
        self._refresh()
        self.changed.emit()

    def _add_row(self):
        rows = self.rows()
        finite = [u for u, _ in rows if u is not None]
        new_upper = (finite[-1] if finite else 0.0) + 3.0
        color = rows[-2][1] if len(rows) >= 2 else "#888888"
        rows.insert(len(rows) - 1, (new_upper, color))
        self.set_rows(rows, emit=True)
        self.table.selectRow(len(rows) - 2)

    def _remove_row(self):
        rows = self.rows()
        if len(rows) <= MIN_CLASSES:
            return
        sel = self.table.currentRow()
        if sel < 0:
            sel = len(rows) - 2
        if sel == len(rows) - 1:
            # the open class stays; remove the second-to-last one instead,
            # the open class then starts earlier and keeps its color
            sel = len(rows) - 2
        rows.pop(sel)
        self.set_rows(rows, emit=True)

    def is_valid(self):
        return self.validate() is None
