"""Dialog for configuring a LibreSolvE Model block in OctaLink."""
from __future__ import annotations

import os
from pathlib import Path

from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from libresolve_runtime import LibreSolvEClient
from libresolve_support import (
    AUTO_UNITS_KEY,
    EQUATIONS_KEY,
    FILE_KEY,
    INPUTS_KEY,
    OUTPUTS_KEY,
    LibreSolvEError,
    discover_libresolve,
    parse_bool_param,
    read_interface,
    require_libresolve,
    resolve_model_source,
)

_TEMPLATE_LSE = """{ LibreSolvE / EES Model for OctaLink }
$UnitSystem SI C kPa kJ mass

T_in = 500 [C]
P_in = 8000 [kPa]
h_out = Enthalpy(Water, T=T_in, P=P_in)
s_out = Entropy(Water, T=T_in, P=P_in)
"""


class LibreSolvEBlockDialog(QDialog):
    """Configure a LibreSolvE Model block (file or inline equations, ports, Auto-SI, live test)."""

    def __init__(self, block, document_path: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"LibreSolvE Model: {block.name}")
        self.resize(680, 520)
        self._block = block
        self._doc_dir = Path(document_path).resolve().parent if document_path else Path.cwd()
        self.result_params: dict[str, str] | None = None

        lay = QVBoxLayout(self)

        # Status line
        found = discover_libresolve()
        status_text = f"CLI: {found}" if found else "CLI: not found (set OCTALINK_LIBRESOLVE or install lse on PATH)"
        self.status_lbl = QLabel(status_text)
        lay.addWidget(self.status_lbl)

        tabs = QTabWidget()
        lay.addWidget(tabs, 1)

        # Tab 1: Ports & File
        cfg = QWidget()
        form = QFormLayout(cfg)

        file_row = QHBoxLayout()
        self.file_edit = QLineEdit(str(block.params.get(FILE_KEY, "")))
        self.file_edit.setPlaceholderText("Optional path to .lse / .ees file (leave empty to use inline Equations tab)")
        btn_browse = QPushButton("Browse...")
        btn_browse.clicked.connect(self._browse_file)
        btn_new = QPushButton("Template")
        btn_new.clicked.connect(self._load_template)
        file_row.addWidget(self.file_edit, 1)
        file_row.addWidget(btn_browse)
        file_row.addWidget(btn_new)
        form.addRow("Model file:", file_row)

        self.inputs_edit = QLineEdit(str(block.params.get(INPUTS_KEY, "")))
        self.inputs_edit.setPlaceholderText("e.g. T_in, P_in  (comma-separated EES input variables)")
        form.addRow("Inputs:", self.inputs_edit)

        self.outputs_edit = QLineEdit(str(block.params.get(OUTPUTS_KEY, "")))
        self.outputs_edit.setPlaceholderText("e.g. h_out, s_out  (comma-separated EES output variables)")
        form.addRow("Outputs:", self.outputs_edit)

        self.auto_units_cb = QCheckBox("Enable Auto-Units coherent SI conversion ({$UNITS auto})")
        self.auto_units_cb.setChecked(parse_bool_param(block.params.get(AUTO_UNITS_KEY, "false")))
        form.addRow("", self.auto_units_cb)

        self.test_output = QPlainTextEdit()
        self.test_output.setReadOnly(True)
        self.test_output.setFont(QFont("Consolas", 9))
        self.test_output.setPlaceholderText("Click 'Test Solve' to verify equations and output ports with lse.")
        form.addRow("Verification:", self.test_output)

        tabs.addTab(cfg, "Configuration")

        # Tab 2: Equations Source
        src_tab = QWidget()
        src_lay = QVBoxLayout(src_tab)
        self.equations_edit = QPlainTextEdit()
        self.equations_edit.setFont(QFont("Consolas", 10))
        eq_text = str(block.params.get(EQUATIONS_KEY, ""))
        file_path = str(block.params.get(FILE_KEY, "")).strip()
        if not eq_text and file_path and os.path.isfile(file_path):
            try:
                eq_text = Path(file_path).read_text(encoding="utf-8-sig")
            except OSError:
                pass
        self.equations_edit.setPlainText(eq_text)
        src_lay.addWidget(self.equations_edit, 1)
        tabs.addTab(src_tab, "Equations (.lse)")

        # Buttons
        btn_row = QHBoxLayout()
        btn_test = QPushButton("Test Solve")
        btn_test.clicked.connect(self._test_solve)
        btn_row.addWidget(btn_test)
        btn_row.addStretch(1)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self._accept)
        box.rejected.connect(self.reject)
        btn_row.addWidget(box)
        lay.addLayout(btn_row)

    def _browse_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select LibreSolvE / EES Model", str(self._doc_dir),
            "EES / LibreSolvE Models (*.lse *.ees *.ris);;All Files (*)"
        )
        if path:
            self.file_edit.setText(path)
            try:
                self.equations_edit.setPlainText(Path(path).read_text(encoding="utf-8-sig"))
            except OSError:
                pass

    def _load_template(self) -> None:
        self.file_edit.clear()
        self.equations_edit.setPlainText(_TEMPLATE_LSE.strip())
        if not self.inputs_edit.text().strip():
            self.inputs_edit.setText("T_in, P_in")
        if not self.outputs_edit.text().strip():
            self.outputs_edit.setText("h_out, s_out")

    def _collect_params(self) -> dict[str, str]:
        file_path = self.file_edit.text().strip()
        eq_text = self.equations_edit.toPlainText().strip()
        if file_path and eq_text and os.path.isfile(file_path):
            try:
                Path(file_path).write_text(eq_text + "\n", encoding="utf-8")
            except OSError:
                pass
        return {
            FILE_KEY: file_path,
            EQUATIONS_KEY: "" if file_path else eq_text,
            INPUTS_KEY: self.inputs_edit.text().strip(),
            OUTPUTS_KEY: self.outputs_edit.text().strip(),
            AUTO_UNITS_KEY: "true" if self.auto_units_cb.isChecked() else "false",
        }

    def _test_solve(self) -> None:
        params = self._collect_params()
        try:
            install = require_libresolve()
            info = read_interface(params)
            source, base_dir = resolve_model_source(params, self._doc_dir)
            client = LibreSolvEClient(install.executable)
            try:
                res = client.solve(
                    source=source,
                    outputs=info["outputs"],
                    auto_units=info["auto_units"],
                    base_dir=str(base_dir) if base_dir else "",
                )
            finally:
                client.close()
            lines = [f"OK ({res.get('elapsedMs', 0):.2f} ms) | {res.get('unitSystem', '')}"]
            for k, v in res.get("values", {}).items():
                lines.append(f"  {k} = {v:.10g}")
            self.test_output.setPlainText("\n".join(lines))
        except Exception as exc:
            self.test_output.setPlainText(f"ERROR: {exc}")

    def _accept(self) -> None:
        params = self._collect_params()
        try:
            read_interface(params)
            resolve_model_source(params, self._doc_dir)
        except LibreSolvEError as exc:
            QMessageBox.warning(self, "Invalid LibreSolvE Block", str(exc))
            return
        self.result_params = params
        self.accept()
