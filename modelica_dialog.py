"""The editor's dialogs for Modelica blocks: choose, write, compile and set parameters."""
import threading
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout,
)

from modelica_support import (CLASS_KEY, EXTRA_KEY, FILE_KEY, INTERFACE_KEY, OWN_KEYS, ModelicaError, classes_in, configure,
                              discover_jmodelica, read_interface)

TEMPLATE = """model {name} "First-order lag"
  parameter Real k = 1 "Gain";
  parameter Real T(unit = "s", min = 1e-9) = 1 "Time constant";
  input Real u;
  output Real y;
protected
  Real x(start = 0, fixed = true);
equation
  T*der(x) = k*u - x;
  y = x;
end {name};
"""


def jmodelica_status():
    found = discover_jmodelica()
    if found:
        return f"JModelica {found.version} ({found.source})"
    return "JModelica was not found. Modelica source cannot be compiled; .fmu files work."


class CompileWorker(QThread):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, params, parent=None):
        super().__init__(parent)
        self.params, self.cancel_event = params, threading.Event()

    def run(self):
        try:
            result = configure(self.params, cancel_check=self.cancel_event.is_set)
        except Exception as exc:
            self.failed.emit("" if self.cancel_event.is_set() else str(exc))
        else:
            self.done.emit(result)


class ModelicaBlockDialog(QDialog):
    """Edits a copy of the block's parameters; ``name`` and ``params`` hold the result."""

    def __init__(self, name, params, parent=None, directory=""):
        super().__init__(parent)
        self.setWindowTitle(f"Modelica Model: {name}")
        self.resize(720, 620)
        self.name, self.params = name, dict(params)
        self.directory = directory
        self.worker = None
        self.source_path, self.source_text = None, ""
        layout = QVBoxLayout(self)
        intro = QLabel("Choose a Modelica file and the class to simulate, or an FMI 2.0 model-exchange .fmu file. "
                       "Compiling reads the model's inputs, outputs and parameters.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.name_edit = QLineEdit(name)
        self.name_edit.setAccessibleName("Block name")
        form.addRow("Block name", self.name_edit)
        row = QHBoxLayout()
        self.file_edit = QLineEdit(str(params.get(FILE_KEY, "")))
        self.file_edit.setAccessibleName("Model file")
        self.file_edit.setPlaceholderText("Model.mo, package.mo or model.fmu (empty: a library class)")
        self.file_edit.editingFinished.connect(self.load_source)
        row.addWidget(self.file_edit)
        self.browse_button, self.new_button = QPushButton("Browse…"), QPushButton("New…")
        self.browse_button.clicked.connect(self.browse)
        self.new_button.clicked.connect(self.create)
        row.addWidget(self.browse_button)
        row.addWidget(self.new_button)
        form.addRow("Model file", row)
        self.class_combo = QComboBox()
        self.class_combo.setEditable(True)
        self.class_combo.setAccessibleName("Model class")
        self.class_combo.setCurrentText(str(params.get(CLASS_KEY, "")))
        form.addRow("Model class", self.class_combo)
        self.extra_edit = QLineEdit(str(params.get(EXTRA_KEY, "")))
        self.extra_edit.setAccessibleName("Extra outputs")
        self.extra_edit.setPlaceholderText("internal variables that get an output port too, for example x, motor.phi")
        form.addRow("Extra outputs", self.extra_edit)
        layout.addLayout(form)

        row = QHBoxLayout()
        self.compile_button = QPushButton("Compile")
        self.compile_button.clicked.connect(self.compile)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop)
        self.busy = QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.hide()
        self.toolchain = QLabel(jmodelica_status())
        self.toolchain.setStyleSheet("color: #666;")
        self.toolchain.setWordWrap(True)
        for widget in (self.compile_button, self.stop_button, self.busy):
            row.addWidget(widget)
        row.addWidget(self.toolchain, 1)
        layout.addLayout(row)

        self.tabs = QTabWidget()
        self.table = QTableWidget(0, 5)
        self.table.setObjectName("modelicaParameters")
        self.table.setAccessibleName("Modelica parameters")
        self.table.setHorizontalHeaderLabels(["Parameter", "Value", "Default", "Unit", "Description"])
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tabs.addTab(self.table, "Parameters")
        self.source = QPlainTextEdit()
        self.source.setAccessibleName("Modelica source")
        self.source.setFont(QFont("Consolas", 10))
        self.source.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.source.textChanged.connect(self.refresh_classes)
        self.tabs.addTab(self.source, "Source")
        layout.addWidget(self.tabs, 1)
        self.status = QPlainTextEdit()
        self.status.setReadOnly(True)
        self.status.setAccessibleName("Compiler messages")
        self.status.setMaximumHeight(110)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.load_source()
        self.show_interface()

    # ---- file and source

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open Modelica Model or FMU", self.file_edit.text() or self.directory,
                                              "Modelica models and FMUs (*.mo *.fmu);;All files (*)")
        if path:
            self.set_file(path)

    def create(self):
        path, _ = QFileDialog.getSaveFileName(self, "New Modelica Model", str(Path(self.directory) / "Model.mo"),
                                              "Modelica (*.mo)")
        if not path:
            return
        path = Path(path).with_suffix(".mo")
        name = "".join(c if c.isalnum() and c.isascii() else "_" for c in path.stem)
        name = name if name[:1].isalpha() else "M" + name
        try:
            path.write_text(TEMPLATE.format(name=name), encoding="utf-8")
        except OSError as exc:
            self.report(str(exc))
            return
        self.set_file(str(path))
        self.tabs.setCurrentWidget(self.source)

    def set_file(self, path):
        self.file_edit.setText(path)
        self.class_combo.setCurrentText("")
        self.load_source()

    def load_source(self):
        """Show the chosen file, unless it is already shown."""
        path = Path(self.file_edit.text().strip()) if self.file_edit.text().strip() else None
        if path == self.source_path and path is not None:
            return
        text = ""
        if path is not None and path.suffix.lower() == ".mo":
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                self.report(f"Cannot show {path.name}: {exc}")
                path = None
        else:
            path = None
        self.source_path, self.source_text = path, text
        self.source.setPlainText(text)
        self.source.setReadOnly(path is None)
        self.class_combo.setEnabled(not self.file_edit.text().strip().lower().endswith(".fmu"))
        self.refresh_classes()

    def refresh_classes(self):
        chosen = self.class_combo.currentText()
        names = classes_in(self.source.toPlainText())
        self.class_combo.clear()
        self.class_combo.addItems(names)
        self.class_combo.setCurrentText(chosen or (names[-1] if names else ""))

    def save_source(self):
        text = self.source.toPlainText()
        if self.source_path is not None and text != self.source_text:
            self.source_path.write_text(text, encoding="utf-8")
            self.source_text = text

    # ---- compilation

    def collect(self):
        """The parameters as entered, keeping only the values that differ from nothing."""
        fmu = self.file_edit.text().strip().lower().endswith(".fmu")
        params = {FILE_KEY: self.file_edit.text().strip(),
                  CLASS_KEY: "" if fmu else self.class_combo.currentText().strip(),
                  EXTRA_KEY: self.extra_edit.text().strip(),
                  INTERFACE_KEY: self.params.get(INTERFACE_KEY, "")}
        for row in range(self.table.rowCount()):
            value = self.table.item(row, 1).text().strip()
            if value:
                params[self.table.item(row, 0).text()] = value
        return params

    def compile(self):
        if self.worker is not None:
            return
        try:
            self.save_source()
        except OSError as exc:
            self.report(f"Could not save the source: {exc}")
            return
        self.set_busy(True)
        self.report("Compiling…")
        self.worker = CompileWorker(self.collect(), self)
        self.worker.done.connect(self.compiled)
        self.worker.failed.connect(lambda message: self.report(message or "Compilation stopped."))
        self.worker.finished.connect(self.finished_compiling)
        self.worker.start()

    def stop(self):
        if self.worker is not None:
            self.worker.cancel_event.set()

    def compiled(self, params):
        self.params = params
        self.show_interface()
        self.tabs.setCurrentWidget(self.table)
        data = read_interface(params)
        self.report(f"Compiled. {self.describe(data)}")

    def finished_compiling(self):
        self.worker.deleteLater()
        self.worker = None
        self.set_busy(False)

    def set_busy(self, busy):
        self.busy.setVisible(busy)
        self.stop_button.setEnabled(busy)
        for widget in (self.compile_button, self.browse_button, self.new_button, self.file_edit, self.class_combo,
                       self.extra_edit, self.table, self.source, self.buttons):
            widget.setEnabled(not busy)
        if not busy:
            self.class_combo.setEnabled(not self.file_edit.text().strip().lower().endswith(".fmu"))

    @staticmethod
    def describe(data):
        def names(ports):
            return ", ".join(p["name"] for p in ports) or "none"
        return (f"Inputs: {names(data['inputs'])}. Outputs: {names(data['outputs'])}. "
                f"{data['states']} continuous state(s), {data['indicators']} event indicator(s).")

    def report(self, message):
        self.status.setPlainText(message)

    def show_interface(self):
        try:
            data = read_interface(self.params)
        except ModelicaError as exc:
            self.report(str(exc))
            return
        self.table.setRowCount(0)
        for parameter in data["parameters"]:
            row = self.table.rowCount()
            self.table.insertRow(row)
            cells = (parameter["name"], str(self.params.get(parameter["name"], "")),
                     {"Boolean": {"1": "true", "0": "false"}}.get(parameter["type"], {}).get(parameter["start"],
                                                                                            parameter["start"]),
                     parameter["unit"], parameter["description"])
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column != 1:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, column, item)
        self.table.resizeColumnToContents(0)
        if str(self.params.get(INTERFACE_KEY, "")).strip():
            self.report(self.describe(data))

    # ---- closing

    def accept(self):
        if self.worker is not None:
            return
        params = self.collect()
        compiled = {key: self.params.get(key, "") for key in OWN_KEYS}
        changed = (any(params[key] != compiled[key] for key in (FILE_KEY, CLASS_KEY, EXTRA_KEY))
                   or self.source.toPlainText() != self.source_text)
        if changed and (params[FILE_KEY] or params[CLASS_KEY]):
            self.report("The model changed. Compile it first, so that the block's ports match it.")
            return
        self.name, self.params = self.name_edit.text().strip(), params
        super().accept()

    def reject(self):
        if self.worker is not None:
            self.stop()
            self.worker.wait(15000)
        super().reject()


def choose_jmodelica(parent, current):
    """Ask for a JModelica directory. None when cancelled, '' for automatic discovery."""
    dialog = QDialog(parent)
    dialog.setWindowTitle("JModelica Settings")
    dialog.resize(560, 170)
    layout = QVBoxLayout(dialog)
    text = QLabel("Directory of an unpacked JModelica bundle or wheel. Leave blank to find it automatically: "
                  "OCTALINK_JMODELICA, JMODELICA_HOME, the jmodelica Python package, or a jmodelica command on PATH.")
    text.setWordWrap(True)
    layout.addWidget(text)
    row = QHBoxLayout()
    edit = QLineEdit(current)
    edit.setAccessibleName("JModelica directory")
    browse = QPushButton("Browse…")

    def choose():
        path = QFileDialog.getExistingDirectory(dialog, "JModelica Directory", edit.text())
        if path:
            edit.setText(path)
    browse.clicked.connect(choose)
    row.addWidget(edit)
    row.addWidget(browse)
    layout.addLayout(row)
    status = QLabel(jmodelica_status())
    status.setWordWrap(True)
    layout.addWidget(status)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)

    def accept():
        path = edit.text().strip()
        if path and discover_jmodelica(path) is None:
            status.setText(f"{path} is not a JModelica installation: lib/Compiler.jar is missing.")
            return
        dialog.accept()
    buttons.accepted.connect(accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return edit.text().strip()
