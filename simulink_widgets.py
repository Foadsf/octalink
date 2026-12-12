# SPDX-License-Identifier: GPL-3.0-or-later
"""Authentic Simulink-style Scope, XY Graph, Configuration Parameters, and Data Inspector."""

from __future__ import annotations

import csv
import math
from pathlib import Path

import numpy as np
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from matplotlib.backends.backend_qtagg import (
    FigureCanvasQTAgg as FigureCanvas,
    NavigationToolbar2QT as NavigationToolbar,
)
from matplotlib.figure import Figure

from octalink_engine_support import SOLVER_LABELS

SIMULINK_DARK_COLORS = ["#FFE600", "#00E676", "#00B0FF", "#FF5252", "#E040FB", "#FFAB40"]
SIMULINK_LIGHT_COLORS = ["#0072BD", "#D95319", "#EDB120", "#7E2F8E", "#77AC30", "#4DBEEE"]


class EnhancedScopeDialog(QDialog):
    """Simulink-authentic Scope with Dark/Light theme, Stacked/Overlay layout, Cursors, and Stats."""

    def __init__(self, block, parent=None, icon=None) -> None:
        super().__init__(parent)
        self.block = block
        self.setWindowTitle(f"Scope — {block.name}")
        if icon is not None:
            self.setWindowIcon(icon)
        self.resize(900, 600)

        self._t = np.asarray(block.scope_t, dtype=float)
        raw_y = np.asarray(block.scope_y, dtype=float)
        if raw_y.size and raw_y.ndim == 1:
            raw_y = raw_y.reshape(-1, 1)
        self._y = raw_y
        self._n_ch = raw_y.shape[1] if raw_y.ndim == 2 and raw_y.size else 0
        self._labels = [
            block.scope_labels[i] if i < len(block.scope_labels) else f"Channel {i + 1}"
            for i in range(self._n_ch)
        ]

        self._dark_style = True
        self._stacked = False
        self._cursors_on = False
        self._stats_on = False

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 6)
        root.setSpacing(4)

        # Simulink Scope top action bar
        tb = QHBoxLayout()
        self.btn_layout = QPushButton("Layout: Overlay")
        self.btn_layout.setCheckable(True)
        self.btn_layout.toggled.connect(self._toggle_layout)
        tb.addWidget(self.btn_layout)

        self.btn_style = QPushButton("Style: Dark")
        self.btn_style.setCheckable(True)
        self.btn_style.toggled.connect(self._toggle_style)
        tb.addWidget(self.btn_style)

        self.btn_cursors = QPushButton("Cursors")
        self.btn_cursors.setCheckable(True)
        self.btn_cursors.toggled.connect(self._toggle_cursors)
        tb.addWidget(self.btn_cursors)

        self.btn_stats = QPushButton("Signal Statistics")
        self.btn_stats.setCheckable(True)
        self.btn_stats.toggled.connect(self._toggle_stats)
        tb.addWidget(self.btn_stats)

        tb.addStretch()
        btn_png = QPushButton("Export Image...")
        btn_png.clicked.connect(self._export_image)
        tb.addWidget(btn_png)
        btn_csv = QPushButton("Export CSV...")
        btn_csv.clicked.connect(self._export_csv)
        tb.addWidget(btn_csv)
        root.addLayout(tb)

        self.fig = Figure(figsize=(8.0, 4.8), dpi=100)
        self.canvas = FigureCanvas(self.fig)
        self.mpl_toolbar = NavigationToolbar(self.canvas, self)
        self.mpl_toolbar.setStyleSheet("background: #F0F0F0; color: #242424; border: none;")
        root.addWidget(self.mpl_toolbar)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(self.canvas)

        # Cursor readout & sliders panel
        self.cursor_panel = QWidget()
        cp_lay = QVBoxLayout(self.cursor_panel)
        cp_lay.setContentsMargins(4, 4, 4, 4)
        cp_lay.setSpacing(4)
        s_row = QHBoxLayout()
        n_max = max(1, len(self._t) - 1)
        self.s1 = QSlider(Qt.Orientation.Horizontal)
        self.s1.setRange(0, n_max)
        self.s1.setValue(int(n_max * 0.2))
        self.s1.valueChanged.connect(self._replot)
        self.s2 = QSlider(Qt.Orientation.Horizontal)
        self.s2.setRange(0, n_max)
        self.s2.setValue(int(n_max * 0.7))
        self.s2.valueChanged.connect(self._replot)
        s_row.addWidget(QLabel("Cursor 1:"))
        s_row.addWidget(self.s1, 1)
        s_row.addWidget(QLabel("Cursor 2:"))
        s_row.addWidget(self.s2, 1)
        cp_lay.addLayout(s_row)
        self.cursor_readout = QLabel()
        self.cursor_readout.setStyleSheet("font-family: Consolas, monospace; font-size: 11px;")
        cp_lay.addWidget(self.cursor_readout)
        self.cursor_panel.hide()
        root.addWidget(self.cursor_panel)

        # Signal Statistics table
        self.stats_table = QTableWidget(0, 7)
        self.stats_table.setHorizontalHeaderLabels(
            ["Signal", "Min", "Max", "Mean", "RMS", "Peak-to-Peak", "Final"]
        )
        self.stats_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.stats_table.setMaximumHeight(160)
        self.stats_table.hide()
        self.splitter.addWidget(self.stats_table)
        root.addWidget(self.splitter, 1)

        self._populate_stats()
        self._replot()

    def _populate_stats(self) -> None:
        self.stats_table.setRowCount(self._n_ch)
        for ch in range(self._n_ch):
            y = self._y[:, ch]
            vals = [
                self._labels[ch],
                f"{float(np.min(y)):.6g}",
                f"{float(np.max(y)):.6g}",
                f"{float(np.mean(y)):.6g}",
                f"{float(np.sqrt(np.mean(y ** 2))):.6g}",
                f"{float(np.ptp(y)):.6g}",
                f"{float(y[-1]):.6g}",
            ]
            for col, txt in enumerate(vals):
                it = QTableWidgetItem(txt)
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.stats_table.setItem(ch, col, it)

    def _toggle_layout(self, checked: bool) -> None:
        self._stacked = checked
        self.btn_layout.setText("Layout: Stacked" if checked else "Layout: Overlay")
        self._replot()

    def _toggle_style(self, checked: bool) -> None:
        self._dark_style = not checked
        self.btn_style.setText("Style: Light" if checked else "Style: Dark")
        self._replot()

    def _toggle_cursors(self, checked: bool) -> None:
        self._cursors_on = checked
        self.cursor_panel.setVisible(checked and len(self._t) > 1)
        self._replot()

    def _toggle_stats(self, checked: bool) -> None:
        self._stats_on = checked
        self.stats_table.setVisible(checked)

    def _replot(self) -> None:
        self.fig.clear()
        bg_fig = "#1E1E1E" if self._dark_style else "#FFFFFF"
        bg_ax = "#121212" if self._dark_style else "#FFFFFF"
        fg = "#E0E0E0" if self._dark_style else "#1F2933"
        grid_c = "#888888" if self._dark_style else "#CBD2D9"
        palette = SIMULINK_DARK_COLORS if self._dark_style else SIMULINK_LIGHT_COLORS

        self.fig.patch.set_facecolor(bg_fig)

        if self._n_ch == 0 or len(self._t) == 0:
            ax = self.fig.add_subplot(111)
            ax.set_facecolor(bg_ax)
            ax.text(0.5, 0.5, "No simulation data yet. Click 'Run' first.",
                    color=fg, ha="center", va="center", transform=ax.transAxes)
            self.canvas.draw()
            return

        i1 = min(self.s1.value(), len(self._t) - 1)
        i2 = min(self.s2.value(), len(self._t) - 1)
        t1, t2 = float(self._t[i1]), float(self._t[i2])

        if self._stacked and self._n_ch > 1:
            axes = [self.fig.add_subplot(self._n_ch, 1, ch + 1) for ch in range(self._n_ch)]
            for ch, ax in enumerate(axes):
                ax.set_facecolor(bg_ax)
                ax.plot(self._t, self._y[:, ch], color=palette[ch % len(palette)], linewidth=1.9, label=self._labels[ch])
                ax.set_ylabel(self._labels[ch], color=fg, fontsize=9)
                ax.tick_params(colors=fg, labelsize=8)
                ax.grid(True, linestyle="--", alpha=0.35, color=grid_c)
                if self._cursors_on:
                    ax.axvline(t1, color="#FF9800", linestyle=":", linewidth=1.3)
                    ax.axvline(t2, color="#00E5FF", linestyle=":", linewidth=1.3)
                if ch == 0:
                    ax.set_title(self.block.params.get("title", self.block.name), color=fg, fontsize=11)
            axes[-1].set_xlabel("Time (s)", color=fg)
        else:
            ax = self.fig.add_subplot(111)
            ax.set_facecolor(bg_ax)
            for ch in range(self._n_ch):
                ax.plot(self._t, self._y[:, ch], color=palette[ch % len(palette)], linewidth=2.0, label=self._labels[ch])
            if self._cursors_on:
                ax.axvline(t1, color="#FF9800", linestyle=":", linewidth=1.4, label=f"C1 ({t1:.4g}s)")
                ax.axvline(t2, color="#00E5FF", linestyle=":", linewidth=1.4, label=f"C2 ({t2:.4g}s)")
            ax.legend(facecolor=bg_fig, edgecolor="#555555" if self._dark_style else "#CBD2D9", labelcolor=fg, loc="best")
            ax.set_title(self.block.params.get("title", self.block.name), color=fg, fontsize=11)
            ax.set_xlabel("Time (s)", color=fg)
            ax.set_ylabel("Amplitude", color=fg)
            ax.tick_params(colors=fg)
            ax.grid(True, linestyle="--", alpha=0.35, color=grid_c)

        if self._cursors_on and self._n_ch >= 1:
            dt_c = t2 - t1
            freq = f"{abs(1.0 / dt_c):.4g} Hz" if abs(dt_c) > 1e-12 else "∞"
            y1, y2 = float(self._y[i1, 0]), float(self._y[i2, 0])
            self.cursor_readout.setText(
                f"T1 = {t1:.5g} s   |   T2 = {t2:.5g} s   |   ΔT = {dt_c:.5g} s   |   1/|ΔT| = {freq}   |   "
                f"Ch1: Y1 = {y1:.5g}, Y2 = {y2:.5g}, ΔY = {y2 - y1:.5g}"
            )

        self.fig.tight_layout()
        self.canvas.draw()

    def _export_image(self) -> None:
        fname, _ = QFileDialog.getSaveFileName(
            self, "Export Scope Image", f"{self.block.name}.png", "PNG (*.png);;SVG (*.svg);;PDF (*.pdf)"
        )
        if fname:
            self.fig.savefig(fname, dpi=200, facecolor=self.fig.get_facecolor())

    def _export_csv(self) -> None:
        if self._n_ch == 0:
            return
        fname, _ = QFileDialog.getSaveFileName(self, "Export Scope CSV", f"{self.block.name}.csv", "CSV (*.csv)")
        if fname:
            with open(fname, "w", newline="", encoding="utf-8") as fp:
                w = csv.writer(fp)
                w.writerow(["time"] + self._labels)
                for i in range(len(self._t)):
                    w.writerow([f"{self._t[i]:.17g}"] + [f"{self._y[i, c]:.17g}" for c in range(self._n_ch)])


class XYGraphDialog(QDialog):
    """Simulink XY Graph sink dialog plotting Channel 1 (X) vs Channel 2 (Y)."""

    def __init__(self, block, parent=None, icon=None) -> None:
        super().__init__(parent)
        self.block = block
        self.setWindowTitle(f"XY Graph — {block.name}")
        if icon is not None:
            self.setWindowIcon(icon)
        self.resize(680, 560)

        lay = QVBoxLayout(self)
        self.fig = Figure(figsize=(6.2, 5.0), dpi=100)
        self.canvas = FigureCanvas(self.fig)
        lay.addWidget(NavigationToolbar(self.canvas, self))
        lay.addWidget(self.canvas, 1)

        ax = self.fig.add_subplot(111)
        y = np.asarray(block.scope_y, dtype=float)
        if y.ndim == 2 and y.shape[1] >= 2 and y.shape[0] > 0:
            xs, ys = y[:, 0], y[:, 1]
            ax.plot(xs, ys, color="#0072BD", linewidth=1.8, label="Trajectory")
            ax.plot(xs[0], ys[0], "go", markersize=7, label="Start")
            ax.plot(xs[-1], ys[-1], "rs", markersize=7, label="End")
            ax.legend(loc="best")
            xl = block.scope_labels[0] if len(block.scope_labels) > 0 else "X"
            yl = block.scope_labels[1] if len(block.scope_labels) > 1 else "Y"
            ax.set_xlabel(xl)
            ax.set_ylabel(yl)
        else:
            ax.text(0.5, 0.5, "Connect X (port 1) and Y (port 2), then Run.", ha="center", va="center", transform=ax.transAxes)
        ax.set_title(block.params.get("title", block.name))
        ax.grid(True, linestyle="--", alpha=0.4)
        self.fig.tight_layout()
        self.canvas.draw()


class ConfigParamsDialog(QDialog):
    """Authentic Simulink Model Configuration Parameters (Ctrl+E)."""

    def __init__(self, stop_time: str, dt: str, solver: str, backend: str, curved: bool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Configuration Parameters — Solver & Simulation")
        self.resize(480, 300)

        lay = QVBoxLayout(self)
        form = QFormLayout()

        self.stop_edit = QLineEdit(str(stop_time))
        self.dt_edit = QLineEdit(str(dt))
        self.solver_combo = QComboBox()
        for key, label in SOLVER_LABELS.items():
            self.solver_combo.addItem(label, key)
        idx = self.solver_combo.findData(solver)
        if idx >= 0:
            self.solver_combo.setCurrentIndex(idx)

        self.backend_combo = QComboBox()
        self.backend_combo.addItem("Local Python (Fast Built-in)", "python")
        self.backend_combo.addItem("GNU Octave (External Solver)", "octave")
        bidx = self.backend_combo.findData(backend)
        if bidx >= 0:
            self.backend_combo.setCurrentIndex(bidx)

        self.curved_chk = QCheckBox("Use curved Bezier signal routing")
        self.curved_chk.setChecked(bool(curved))

        form.addRow("Stop time (s):", self.stop_edit)
        form.addRow("Step size / Max step (s):", self.dt_edit)
        form.addRow("Solver:", self.solver_combo)
        form.addRow("Execution Engine:", self.backend_combo)
        form.addRow("Diagram Routing:", self.curved_chk)
        lay.addLayout(form)

        note = QLabel(
            "Tip: Use ode45 (Dormand-Prince) for general nonlinear dynamics, "
            "ode4 (RK4) for fixed-step parity with C99/Octave exports, "
            "and ode14x / SDIRK4 for stiff plants."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #52606D; font-size: 11px;")
        lay.addWidget(note)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def values(self) -> dict:
        return {
            "stop_time": self.stop_edit.text().strip(),
            "dt": self.dt_edit.text().strip(),
            "solver": self.solver_combo.currentData(),
            "backend": self.backend_combo.currentData(),
            "curved": self.curved_chk.isChecked(),
        }


class DataInspectorDialog(QDialog):
    """Simulink Simulation Data Inspector (SDI) — overlay and compare signals across multiple runs."""

    def __init__(self, run_archive: list[dict], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Simulation Data Inspector")
        self.resize(980, 600)
        self._archive = run_archive

        lay = QHBoxLayout(self)
        left = QWidget()
        llay = QVBoxLayout(left)
        llay.setContentsMargins(0, 0, 0, 0)
        llay.addWidget(QLabel("<b>Simulation Runs & Signals</b>"))

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Run / Signal", "Samples"])
        self.tree.setColumnWidth(0, 260)
        self.tree.setColumnWidth(1, 68)
        self.tree.header().setStretchLastSection(False)
        self.tree.itemChanged.connect(self._replot)
        llay.addWidget(self.tree, 1)

        btn_clear = QPushButton("Clear Selection")
        btn_clear.clicked.connect(self._clear_checks)
        llay.addWidget(btn_clear)

        right = QWidget()
        rlay = QVBoxLayout(right)
        rlay.setContentsMargins(0, 0, 0, 0)
        self.fig = Figure(figsize=(7.0, 5.2), dpi=100)
        self.canvas = FigureCanvas(self.fig)
        rlay.addWidget(NavigationToolbar(self.canvas, self))
        rlay.addWidget(self.canvas, 1)

        spl = QSplitter(Qt.Orientation.Horizontal)
        spl.addWidget(left)
        spl.addWidget(right)
        spl.setSizes([280, 680])
        lay.addWidget(spl, 1)

        self._populate()
        self._replot()

    def _populate(self) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        for r_idx, run in enumerate(self._archive):
            run_item = QTreeWidgetItem([run["name"], str(run.get("samples", ""))])
            self.tree.addTopLevelItem(run_item)
            for sig_idx, sig in enumerate(run["signals"]):
                child = QTreeWidgetItem([sig["label"], str(len(sig["t"]))])
                child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                # Auto-check first signal of latest 2 runs for immediate comparison
                auto = (r_idx >= len(self._archive) - 2) and (sig_idx == 0)
                child.setCheckState(0, Qt.CheckState.Checked if auto else Qt.CheckState.Unchecked)
                child.setData(0, Qt.ItemDataRole.UserRole, (run["name"], sig))
                run_item.addChild(child)
            run_item.setExpanded(True)
        self.tree.blockSignals(False)

    def _clear_checks(self) -> None:
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            for j in range(top.childCount()):
                top.child(j).setCheckState(0, Qt.CheckState.Unchecked)
        self.tree.blockSignals(False)
        self._replot()

    def _replot(self) -> None:
        self.fig.clear()
        ax = self.fig.add_subplot(111)
        plotted = 0
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            for j in range(top.childCount()):
                ch = top.child(j)
                if ch.checkState(0) == Qt.CheckState.Checked:
                    run_name, sig = ch.data(0, Qt.ItemDataRole.UserRole)
                    color = SIMULINK_LIGHT_COLORS[plotted % len(SIMULINK_LIGHT_COLORS)]
                    ax.plot(sig["t"], sig["y"], color=color, linewidth=1.8, label=f"{run_name}: {sig['label']}")
                    plotted += 1
        if plotted:
            ax.legend(loc="best")
        else:
            ax.text(0.5, 0.5, "Check signals on the left to compare runs.", ha="center", va="center", transform=ax.transAxes)
        ax.set_xlabel("Time (s)")
        ax.set_ylabel("Value")
        ax.set_title("Simulation Data Inspector")
        ax.grid(True, linestyle="--", alpha=0.4)
        self.fig.tight_layout()
        self.canvas.draw()
