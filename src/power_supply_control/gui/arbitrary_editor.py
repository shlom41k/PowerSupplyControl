"""Draft-only custom waveform editor. Files contain one normalized period."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QComboBox, QSpinBox, QPlainTextEdit, QLabel,
    QVBoxLayout, QHBoxLayout, QPushButton, QFileDialog, QSplitter, QWidget,
)
import pyqtgraph as pg
from pathlib import Path

from ..arbitrary import (ArbKind, ArbitraryShape, MAX_POINTS, parse_samples,
    samples_from_points, read_samples, samples_text, normalize_samples, preview_cycle)
from .theme import themed, CARD, BLUE, MUTED, FG


class ArbitraryEditor(QDialog):
    """Edit a local copy; Cancel never modifies the caller's draft."""
    def __init__(self, samples, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Arbitrary waveform — Custom")
        self.resize(820, 520)
        self.result_shape = None
        self._updating = False
        root = QVBoxLayout(self)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Edit mode"))
        self.mode = QComboBox()
        self.mode.addItems(["Samples", "Control points"])
        controls.addWidget(self.mode)
        self.count_label = QLabel("Samples per period")
        self.count = QSpinBox()
        self.count.setRange(2, MAX_POINTS)
        self.count.setValue(1024)
        controls.addWidget(self.count_label)
        controls.addWidget(self.count)
        controls.addStretch()
        self.load = QPushButton("Load CSV")
        self.save = QPushButton("Save CSV")
        self.normalize = QPushButton("Normalize")
        for b in (self.load, self.save, self.normalize):
            controls.addWidget(b)
        root.addLayout(controls)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)
        split = QSplitter()
        root.addWidget(split, 1)
        self.text = QPlainTextEdit()
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setPlainText("sample\n" + samples_text(samples))
        split.addWidget(self.text)
        right = QWidget()
        r = QVBoxLayout(right)
        r.setContentsMargins(0,0,0,0)
        self.plot = pg.PlotWidget()
        self.plot.setBackground(themed(CARD))
        self.plot.setLabel("bottom", "Phase (one period)")
        self.plot.setLabel("left", "Normalized level")
        for axis in ("left","bottom"):
            self.plot.getAxis(axis).setPen(pg.mkPen(themed(MUTED)))
            self.plot.getAxis(axis).setTextPen(pg.mkPen(themed(FG)))
        self.plot.showGrid(x=True,y=True,alpha=.25)
        self.curve = self.plot.plot(pen=pg.mkPen(themed(BLUE),width=2))
        self.plot.setXRange(0,1,padding=.02)
        self.plot.setYRange(-1.1,1.1,padding=0)
        r.addWidget(self.plot,1)
        self.info = QLabel()
        self.info.setWordWrap(True)
        r.addWidget(self.info)
        split.addWidget(right)
        split.setSizes([270,510])
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                        QDialogButtonBox.StandardButton.Cancel)
        self.use = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.use.setText("Use waveform")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(120)
        self.timer.timeout.connect(self.refresh)
        self.text.textChanged.connect(self.schedule)
        self.mode.currentIndexChanged.connect(self.change_mode)
        self.count.valueChanged.connect(self.schedule)
        self.load.clicked.connect(self.load_csv)
        self.save.clicked.connect(self.save_csv)
        self.normalize.clicked.connect(self.normalize_values)
        self._sample_text = self.text.toPlainText()
        self._point_text = "phase,level\n0,-1\n0.15,1\n0.45,1\n0.7,-0.5\n1,-1\n"
        self._mode_index = 0
        self._update_hint()
        self.refresh()

    def _update_hint(self):
        points = self.mode.currentIndex() == 1
        self.count.setVisible(points)
        self.count_label.setVisible(points)
        self.hint.setText(
            "Enter phase,level pairs from phase 0 to 1. Linear interpolation creates uniformly spaced samples. "
            "The endpoint at 1 is not stored." if points else
            "One sample per line (optional sample header). Values span -1 to +1; amplitude and offset are set in Output settings.")

    def change_mode(self, index):
        if self._updating:
            return
        if self._mode_index == 0:
            self._sample_text = self.text.toPlainText()
        else:
            self._point_text = self.text.toPlainText()
        self._mode_index = index
        self.text.setPlainText(self._sample_text if index == 0 else self._point_text)
        self._update_hint()
        self.refresh()

    def raw_values(self):
        if self.mode.currentIndex() == 1:
            return samples_from_points(self.text.toPlainText(), self.count.value())
        return parse_samples(self.text.toPlainText())

    def shape(self):
        return ArbitraryShape(ArbKind.CUSTOM, self.raw_values())

    def schedule(self, *_):
        self.use.setEnabled(False)
        self.save.setEnabled(False)
        self.timer.start()

    def refresh(self):
        self.timer.stop()
        try:
            shape = self.shape()
            x,y = preview_cycle(shape)
            self.curve.setData(x,y)
            self.info.setText(f"{len(shape.samples):,} uniformly spaced samples · period repeats")
            self.status.setText("Valid waveform. No device memory written.")
            self.use.setEnabled(True)
            self.save.setEnabled(True)
        except (ValueError, OverflowError) as exc:
            self.curve.setData([],[])
            self.info.clear()
            self.status.setText(str(exc))
            self.use.setEnabled(False)
            self.save.setEnabled(False)

    def _set_samples(self, values):
        text = "sample\n" + samples_text(values)
        if self._mode_index == 1:
            self._point_text = self.text.toPlainText()
        self._updating = True
        try:
            self.mode.setCurrentIndex(0)
            self._mode_index = 0
            self._sample_text = text
            self.text.setPlainText(text)
        finally:
            self._updating = False
        self._update_hint()
        self.refresh()

    def normalize_values(self):
        try:
            values = normalize_samples(self.raw_values())
            self._set_samples(values)
            self.status.setText("Normalized to -1…+1. Result is now a sample list.")
        except (ValueError, OverflowError) as exc:
            self.status.setText(str(exc))

    def load_csv(self):
        path,_ = QFileDialog.getOpenFileName(self, "Load normalized samples", "", "CSV (*.csv);;Text (*.txt);;All files (*)")
        if not path:
            return
        try:
            self._set_samples(read_samples(path))
        except (OSError, ValueError, UnicodeError) as exc:
            self.status.setText(f"Import failed: {exc}")

    def save_csv(self):
        try:
            shape = self.shape()
            path,_ = QFileDialog.getSaveFileName(self, "Save normalized samples", "waveform.csv", "CSV (*.csv)")
            if path:
                target = Path(path)
                if target.suffix.lower() != ".csv":
                    target = target.with_suffix(".csv")
                # QFileDialog already confirms overwrites. Confirm again if
                # suffix correction points at a different existing file.
                if str(target) != path and target.exists():
                    raise ValueError("Select the existing .csv filename explicitly to overwrite.")
                target.write_text("sample\n"+samples_text(shape.samples), encoding="utf-8")
                self.status.setText("Samples saved to CSV.")
        except (OSError, ValueError) as exc:
            self.status.setText(f"Export failed: {exc}")

    def accept(self):
        try:
            self.result_shape = self.shape()
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self.timer.stop()
        super().accept()

    def reject(self):
        self.timer.stop()
        super().reject()
