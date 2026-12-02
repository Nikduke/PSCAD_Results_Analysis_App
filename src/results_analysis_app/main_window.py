from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import math
import threading
from typing import Any, Iterable, Mapping

from PySide6 import QtCore, QtGui, QtWidgets

from results_analysis_app import (
    analysis_engine,
    actions,
    project_scan_cache,
    project_scan_runner,
    reporting,
    resonance_checks,
    rms_analysis,
    scanner,
    storage,
    sustained_sdpf,
    sustained_sdpf_heatmap,
)
from results_analysis_app.background import BackgroundTask, CancelToken, OperationCancelled
from results_analysis_app.exclusions import (
    ExclusionRule,
    normalize_case_run_exclusions,
    normalize_exclusion_rules,
    normalize_high_voltage_exclusions,
)
from results_analysis_app.models import (
    DEFAULT_EVENTS,
    DEFAULT_RESONANCE_CHECKS,
    DEFAULT_VOLTAGES,
    AppSession,
    DashboardFigure,
    ProjectEntry,
    ScopeEntry,
)
from results_analysis_app.project_config import (
    canonical_voltage_key,
    is_number,
    load_project_timing,
    load_voltage_configs,
    normalize_voltage_um_overrides,
)
from results_analysis_app.styles import (
    apply_choice_button_style,
    apply_run_button_style,
    apply_secondary_button_style,
    apply_stop_button_style,
    make_muted_label,
    make_section_label,
)
from results_analysis_app.voltage_envelope import FREQUENCY_FALLBACK_MESSAGE_PREFIX


USER_ROLE_PATH = QtCore.Qt.ItemDataRole.UserRole
USER_ROLE_SCOPE_FOLDER = QtCore.Qt.ItemDataRole.UserRole + 1
USER_ROLE_FIGURE_ID = QtCore.Qt.ItemDataRole.UserRole + 2
USER_ROLE_RMS_SWITCHING_TIME = QtCore.Qt.ItemDataRole.UserRole + 3


class _CtrlSelectableCheckBox(QtWidgets.QCheckBox):
    """A check indicator with the plotting app's click/Ctrl+click behavior."""

    selection_requested = QtCore.Signal(object, bool)

    def __init__(self, text: str, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._control_pressed = False

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:  # noqa: N802 - Qt override name
        self._control_pressed = bool(
            event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier
        )
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:  # noqa: N802 - Qt override name
        self._control_pressed = bool(
            event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier
        )
        super().mouseReleaseEvent(event)
        self._control_pressed = False

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:  # noqa: N802 - Qt override name
        self._control_pressed = bool(
            event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier
        )
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QtGui.QKeyEvent) -> None:  # noqa: N802 - Qt override name
        self._control_pressed = bool(
            event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier
        )
        super().keyReleaseEvent(event)
        self._control_pressed = False

    def nextCheckState(self) -> None:  # noqa: N802 - Qt override name
        self.selection_requested.emit(self, self._control_pressed)


class _RMSCheckListDelegate(QtWidgets.QStyledItemDelegate):
    """Route switching-time clicks through exclusive/Ctrl-toggle selection."""

    selection_requested = QtCore.Signal(int, bool)

    def editorEvent(
        self,
        event: QtCore.QEvent,
        model: QtCore.QAbstractItemModel,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> bool:  # noqa: N802 - Qt override name
        if (
            event.type() == QtCore.QEvent.Type.MouseButtonRelease
            and isinstance(event, QtGui.QMouseEvent)
            and event.button() == QtCore.Qt.MouseButton.LeftButton
        ):
            additive = bool(
                event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier
            )
            self.selection_requested.emit(index.row(), additive)
            return True
        if (
            event.type() == QtCore.QEvent.Type.KeyPress
            and isinstance(event, QtGui.QKeyEvent)
            and event.key() == QtCore.Qt.Key.Key_Space
        ):
            self.selection_requested.emit(index.row(), True)
            return True
        return super().editorEvent(event, model, option, index)


class _VoltagePopupContent(QtWidgets.QWidget):
    """Display the voltage master checkbox and indented child selections."""

    _CHILD_INDENT = 20
    _BRANCH_OFFSET = 8

    def __init__(
        self,
        all_voltages_check: QtWidgets.QCheckBox,
        voltage_checks: Iterable[QtWidgets.QCheckBox],
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.all_voltages_check = all_voltages_check
        self.voltage_checks = list(voltage_checks)
        self.child_rows: list[QtWidgets.QWidget] = []
        self.setMinimumWidth(150)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(6, 2, 8, 2)
        layout.setSpacing(0)
        layout.addWidget(all_voltages_check)
        for check in self.voltage_checks:
            row = QtWidgets.QWidget(self)
            row_layout = QtWidgets.QHBoxLayout(row)
            row_layout.setContentsMargins(self._CHILD_INDENT, 0, 0, 0)
            row_layout.setSpacing(0)
            row_layout.addWidget(check)
            row_layout.addStretch(1)
            row.setMinimumHeight(check.sizeHint().height())
            layout.addWidget(row)
            self.child_rows.append(row)

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # noqa: N802 - Qt override name
        super().paintEvent(event)
        if not self.child_rows:
            return
        margins = self.layout().contentsMargins()
        branch_x = margins.left() + self._BRANCH_OFFSET
        root_y = self.all_voltages_check.geometry().center().y()
        painter = QtGui.QPainter(self)
        color = self.palette().color(QtGui.QPalette.ColorRole.Mid)
        color.setAlpha(180)
        painter.setPen(QtGui.QPen(color, 1))
        child_centres: list[tuple[int, int]] = []
        for row, check in zip(self.child_rows, self.voltage_checks):
            child_y = row.geometry().center().y()
            child_x = row.geometry().left() + check.geometry().left()
            child_centres.append((child_x, child_y))
        painter.drawLine(branch_x, root_y, branch_x, child_centres[-1][1])
        for child_x, child_y in child_centres:
            painter.drawLine(branch_x, child_y, child_x, child_y)


class _RMSPopupContent(QtWidgets.QWidget):
    """Project-specific RMS quantity, element, and time selections."""

    _CHILD_INDENT = 20
    _BRANCH_OFFSET = 8

    def __init__(
        self,
        quantity_checks: Iterable[QtWidgets.QCheckBox],
        real_rms_check: QtWidgets.QCheckBox | None,
        element_checks: Iterable[QtWidgets.QCheckBox],
        switching_time_all_check: QtWidgets.QCheckBox | None = None,
        switching_time_list: QtWidgets.QListWidget | None = None,
        switching_time_start_edit: QtWidgets.QLineEdit | None = None,
        switching_time_end_edit: QtWidgets.QLineEdit | None = None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.quantity_checks = list(quantity_checks)
        self.real_rms_check = real_rms_check
        self.element_checks = list(element_checks)
        self.switching_time_all_check = switching_time_all_check
        self.switching_time_list = switching_time_list
        self.switching_time_start_edit = switching_time_start_edit
        self.switching_time_end_edit = switching_time_end_edit
        self.element_rows: list[QtWidgets.QWidget] = []
        self.setMinimumWidth(400)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(6, 3, 8, 3)
        layout.setSpacing(4)
        quantity_label = QtWidgets.QLabel("Quantities", self)
        quantity_label.setStyleSheet("font-weight: 600;")
        layout.addWidget(quantity_label)
        quantity_row = QtWidgets.QWidget(self)
        quantity_layout = QtWidgets.QHBoxLayout(quantity_row)
        quantity_layout.setContentsMargins(self._CHILD_INDENT, 0, 0, 0)
        quantity_layout.setSpacing(8)
        for check in self.quantity_checks:
            quantity_layout.addWidget(check)
        if self.real_rms_check is not None:
            quantity_layout.addSpacing(8)
            quantity_layout.addWidget(self.real_rms_check)
        quantity_layout.addStretch(1)
        layout.addWidget(quantity_row)

        columns = QtWidgets.QHBoxLayout()
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(14)
        element_column = QtWidgets.QVBoxLayout()
        element_column.setContentsMargins(0, 0, 0, 0)
        element_column.setSpacing(0)
        element_label = QtWidgets.QLabel("MM elements", self)
        element_label.setStyleSheet("font-weight: 600;")
        element_column.addWidget(element_label)
        for check in self.element_checks:
            row = QtWidgets.QWidget(self)
            row_layout = QtWidgets.QHBoxLayout(row)
            row_layout.setContentsMargins(self._CHILD_INDENT, 0, 0, 0)
            row_layout.setSpacing(0)
            row_layout.addWidget(check)
            row_layout.addStretch(1)
            row.setMinimumHeight(check.sizeHint().height())
            element_column.addWidget(row)
            self.element_rows.append(row)
        if not self.element_checks:
            element_column.addWidget(QtWidgets.QLabel("No MM elements available", self))
        element_column.addStretch(1)
        columns.addLayout(element_column, 1)

        switching_column = QtWidgets.QVBoxLayout()
        switching_column.setContentsMargins(0, 0, 0, 0)
        switching_column.setSpacing(0)
        switching_label = QtWidgets.QLabel("Switching times", self)
        switching_label.setStyleSheet("font-weight: 600;")
        switching_column.addWidget(switching_label)
        if self.switching_time_list is not None:
            if self.switching_time_all_check is not None:
                switching_column.addWidget(self.switching_time_all_check)
            switching_column.addWidget(self.switching_time_list)
        elif self.switching_time_start_edit is not None and self.switching_time_end_edit is not None:
            form = QtWidgets.QFormLayout()
            form.setContentsMargins(self._CHILD_INDENT, 0, 0, 0)
            form.setSpacing(3)
            form.addRow("Start time [s]", self.switching_time_start_edit)
            form.addRow("End time [s]", self.switching_time_end_edit)
            switching_column.addLayout(form)
        else:
            switching_column.addWidget(QtWidgets.QLabel("No switching times available", self))
        switching_column.addStretch(1)
        columns.addLayout(switching_column, 1)
        layout.addLayout(columns)

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # noqa: N802 - Qt override name
        super().paintEvent(event)
        if not self.element_rows:
            return
        margins = self.layout().contentsMargins()
        branch_x = margins.left() + self._BRANCH_OFFSET
        label = next(
            (item for item in self.findChildren(QtWidgets.QLabel) if item.text() == "MM elements"),
            None,
        )
        if label is None:
            return
        root_y = label.geometry().center().y()
        painter = QtGui.QPainter(self)
        color = self.palette().color(QtGui.QPalette.ColorRole.Mid)
        color.setAlpha(180)
        painter.setPen(QtGui.QPen(color, 1))
        centres = [(row.geometry().left() + row.layout().contentsMargins().left(), row.geometry().center().y()) for row in self.element_rows]
        painter.drawLine(branch_x, root_y, branch_x, centres[-1][1])
        for child_x, child_y in centres:
            painter.drawLine(branch_x, child_y, child_x, child_y)


def _append_unique_csv(target: list[str], value: object) -> None:
    for part in (item.strip() for item in str(value).split(",")):
        if part and part not in target:
            target.append(part)


def _high_voltage_source(sources: set[str]) -> str:
    normalized = {
        scanner.HIGH_VOLTAGE_SOURCE_ANALYSIS if source in {"", "Full scan"} else source
        for source in sources
    }
    if (
        scanner.HIGH_VOLTAGE_SOURCE_BOTH in normalized
        or {
            scanner.HIGH_VOLTAGE_SOURCE_ANALYSIS,
            scanner.HIGH_VOLTAGE_SOURCE_PSCAD_LOG,
        } <= normalized
    ):
        return scanner.HIGH_VOLTAGE_SOURCE_BOTH
    return next(iter(normalized), scanner.HIGH_VOLTAGE_SOURCE_ANALYSIS)


def _is_pscad_log_high_voltage_row(row: scanner.HighVoltageExclusion) -> bool:
    return row.source in {
        scanner.HIGH_VOLTAGE_SOURCE_PSCAD_LOG,
        scanner.HIGH_VOLTAGE_SOURCE_BOTH,
    } or row.file in scanner.PSCAD_LOG_HIGH_VOLTAGE_SOURCES


def _group_high_voltage_proposals(
    rows: Iterable[scanner.HighVoltageExclusion],
) -> dict[tuple[str, str, int, str], dict[str, Any]]:
    grouped: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    for proposal in rows:
        normalized = normalize_high_voltage_exclusions(
            [(proposal.voltage, proposal.case, proposal.run, proposal.bus)]
        )
        if not normalized:
            continue
        key = normalized[0]
        values = grouped.setdefault(
            key,
            {
                "fault_types": [],
                "measurements": [],
                "signals": [],
                "files": [],
                "excluded_values": [],
                "max_abs": proposal.max_abs,
                "max_value": None,
                "limit": proposal.limit,
                "sources": set(),
                "excluded": False,
            },
        )
        for target, value in (
            (values["fault_types"], proposal.fault_type),
            (values["measurements"], proposal.measurement),
            (values["signals"], proposal.signal),
            (values["files"], proposal.file),
            (values["excluded_values"], proposal.excluded_values),
        ):
            _append_unique_csv(target, value)
        try:
            proposal_max = float(proposal.max_abs)
        except (TypeError, ValueError):
            proposal_max = None
        if proposal_max is not None and (
            values["max_value"] is None or proposal_max > values["max_value"]
        ):
            values["max_abs"] = proposal.max_abs
            values["max_value"] = proposal_max
        if not values["limit"] and proposal.limit:
            values["limit"] = proposal.limit
        source = proposal.source or (
            scanner.HIGH_VOLTAGE_SOURCE_PSCAD_LOG
            if proposal.file in scanner.PSCAD_LOG_HIGH_VOLTAGE_SOURCES
            else scanner.HIGH_VOLTAGE_SOURCE_ANALYSIS
        )
        values["sources"].add(source)
        values["excluded"] = values["excluded"] or proposal.excluded
    return grouped


def _select_project_directories(
    parent: QtWidgets.QWidget,
    initial_directory: Path,
) -> list[str]:
    dialog = QtWidgets.QFileDialog(
        parent,
        "Select PSCAD result project folders",
        str(initial_directory),
    )
    dialog.setOption(QtWidgets.QFileDialog.Option.DontUseNativeDialog, True)
    dialog.setOption(QtWidgets.QFileDialog.Option.ShowDirsOnly, True)
    dialog.setFileMode(QtWidgets.QFileDialog.FileMode.Directory)
    dialog.setLabelText(QtWidgets.QFileDialog.DialogLabel.Accept, "Add selected")
    for view_type, object_name in (
        (QtWidgets.QListView, "listView"),
        (QtWidgets.QTreeView, "treeView"),
    ):
        view = dialog.findChild(view_type, object_name)
        if view is not None:
            view.setSelectionMode(
                QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection
            )
    if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
        return []
    return list(dict.fromkeys(dialog.selectedFiles()))


class _FrequencyFallbackPrompt:
    def __init__(self, message: str) -> None:
        self.message = message
        self.action = "continue"
        self.done = threading.Event()


class MainWindow(QtWidgets.QMainWindow):
    frequency_fallback_prompt_requested = QtCore.Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PSCAD Results Analysis")
        self.session = storage.load_autosave()
        self.session.ensure_full_scope()
        self.project_scans: dict[str, scanner.ProjectScan] = {}
        self.dashboard_figures: dict[str, list[DashboardFigure]] = {}
        self._preview_cache: dict[
            tuple[str, int, str, tuple[str, ...]],
            scanner.ScopePreview,
        ] = {}
        self._mm_catalog_context_by_project: dict[str, Any] = {}
        self._rms_selector_values_by_project: dict[
            str,
            tuple[tuple[int, int], list[str], list[float]],
        ] = {}
        self._rms_catalog_workers: dict[
            str,
            tuple[BackgroundTask, CancelToken],
        ] = {}
        self._fault_types_by_project: dict[str, dict[tuple[str, int], str]] = {}
        self._high_voltage_groups_by_project: dict[
            str,
            tuple[int, dict[tuple[str, str, int, str], dict[str, Any]]],
        ] = {}
        self._loading = False
        self._busy = False
        self._worker: BackgroundTask | None = None
        self._cancel_token: CancelToken | None = None
        self._close_when_idle = False
        self._frequency_fallback_prompted = False
        self._open_settings_after_task = False
        self._table_shortcuts: list[QtGui.QShortcut] = []
        self._autosave_timer = QtCore.QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(750)
        self._autosave_timer.timeout.connect(self._save_autosave_now)
        self._layout_save_timer = QtCore.QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(250)
        self._layout_save_timer.timeout.connect(self._save_splitter_layout)
        self._restoring_splitter_layout = False

        self.frequency_fallback_prompt_requested.connect(self._show_frequency_fallback_prompt)
        self._build_ui()
        self._load_session_to_ui()
        self.refresh_project_scans()

    def _build_ui(self) -> None:
        root = QtWidgets.QWidget(self)
        self.setCentralWidget(root)
        root_layout = QtWidgets.QVBoxLayout(root)
        root_layout.setContentsMargins(6, 6, 6, 6)
        root_layout.setSpacing(6)

        root_layout.addWidget(self._build_top_bar(root))

        self.workspace_splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, root)
        self.left_workspace_splitter = QtWidgets.QSplitter(
            QtCore.Qt.Orientation.Vertical,
            self.workspace_splitter,
        )
        self.project_scope_splitter = QtWidgets.QSplitter(
            QtCore.Qt.Orientation.Horizontal,
            self.left_workspace_splitter,
        )
        self.project_scope_splitter.addWidget(self._build_projects_panel(self.project_scope_splitter))
        self.project_scope_splitter.addWidget(self._build_scopes_panel(self.project_scope_splitter))
        self.project_scope_splitter.setStretchFactor(0, 4)
        self.project_scope_splitter.setStretchFactor(1, 7)
        self.left_workspace_splitter.addWidget(self.project_scope_splitter)
        self.project_exclusions_panel = self._build_project_exclusions_panel(self.left_workspace_splitter)
        self.left_workspace_splitter.addWidget(self.project_exclusions_panel)
        self.left_workspace_splitter.setStretchFactor(0, 1)
        self.left_workspace_splitter.setStretchFactor(1, 1)
        self.workspace_splitter.addWidget(self.left_workspace_splitter)
        self.workspace_splitter.addWidget(self._build_preview_panel(self.workspace_splitter))
        self.workspace_splitter.setStretchFactor(0, 8)
        self.workspace_splitter.setStretchFactor(1, 5)
        self._set_default_splitter_sizes()
        for splitter in self._splitters():
            splitter.splitterMoved.connect(lambda *_args: self._schedule_save_splitter_layout())
        root_layout.addWidget(self.workspace_splitter, 1)
        self._restore_splitter_layout()
        self._build_status_bar()

    def _splitters(self) -> tuple[QtWidgets.QSplitter, ...]:
        return (
            self.workspace_splitter,
            self.left_workspace_splitter,
            self.project_scope_splitter,
        )

    def _set_default_splitter_sizes(self) -> None:
        self.project_scope_splitter.setSizes([400, 720])
        self.left_workspace_splitter.setSizes([560, 460])
        self.workspace_splitter.setSizes([1160, 720])

    def _layout_settings(self) -> QtCore.QSettings:
        return QtCore.QSettings("loMPE", "PSCAD Results Analysis")

    def _restore_splitter_layout(self) -> None:
        self._restoring_splitter_layout = True
        try:
            settings = self._layout_settings()
            for name, splitter in zip(
                ("workspace", "left_workspace", "project_scope"),
                self._splitters(),
            ):
                value = settings.value(f"splitters/{name}")
                if isinstance(value, QtCore.QByteArray) and not value.isEmpty():
                    splitter.restoreState(value)
        finally:
            self._restoring_splitter_layout = False

    def _save_splitter_layout(self) -> None:
        if self._restoring_splitter_layout:
            return
        settings = self._layout_settings()
        for name, splitter in zip(
            ("workspace", "left_workspace", "project_scope"),
            self._splitters(),
        ):
            settings.setValue(f"splitters/{name}", splitter.saveState())
        settings.sync()

    def _schedule_save_splitter_layout(self) -> None:
        if not self._restoring_splitter_layout:
            self._layout_save_timer.start()

    def reset_splitter_layout(self) -> None:
        self._layout_save_timer.stop()
        settings = self._layout_settings()
        settings.remove("splitters")
        settings.sync()
        self._set_default_splitter_sizes()
        self.set_status("Layout reset")

    def _build_status_bar(self) -> None:
        self.status_label = QtWidgets.QLabel("Ready", self)
        self.status_label.setMinimumWidth(420)
        self.busy_progress = QtWidgets.QProgressBar(self)
        self.busy_progress.setRange(0, 0)
        self.busy_progress.setFixedWidth(160)
        self.busy_progress.setVisible(False)
        self.statusBar().addWidget(self.status_label, 1)
        self.statusBar().addPermanentWidget(self.busy_progress)

    def _panel(self, parent: QtWidgets.QWidget) -> QtWidgets.QFrame:
        panel = QtWidgets.QFrame(parent)
        panel.setObjectName("panel")
        return panel

    def _add_top_bar_divider(
        self,
        layout: QtWidgets.QHBoxLayout,
        parent: QtWidgets.QWidget,
    ) -> None:
        layout.addSpacing(6)
        divider = QtWidgets.QFrame(parent)
        divider.setObjectName("topBarDivider")
        divider.setFrameShape(QtWidgets.QFrame.Shape.VLine)
        divider.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
        divider.setLineWidth(1)
        divider.setMidLineWidth(0)
        divider.setFixedHeight(20)
        layout.addWidget(divider)
        layout.addSpacing(6)

    def _build_top_bar(self, parent: QtWidgets.QWidget) -> QtWidgets.QWidget:
        bar = QtWidgets.QWidget(parent)
        bar.setObjectName("topBar")
        layout = QtWidgets.QHBoxLayout(bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.project_controls_group = QtWidgets.QGroupBox("Project: —", bar)
        self.project_controls_group.setObjectName("projectControlsGroup")
        project_layout = QtWidgets.QHBoxLayout(self.project_controls_group)
        project_layout.setContentsMargins(8, 5, 8, 5)
        project_layout.setSpacing(6)
        layout.addWidget(self.project_controls_group, 1)

        self.settings_button = QtWidgets.QPushButton("Settings", self.project_controls_group)
        self.settings_button.setMinimumWidth(88)
        apply_secondary_button_style(self.settings_button)
        self.settings_button.setToolTip("Analysis and chart settings.")
        self.settings_button.clicked.connect(self.open_settings_dialog)
        project_layout.addWidget(self.settings_button)

        project_layout.addSpacing(12)
        self.voltage_checks: dict[str, _CtrlSelectableCheckBox] = {}
        self.all_voltages_check: QtWidgets.QCheckBox | None = None
        self.voltage_button = QtWidgets.QPushButton("Voltages", self.project_controls_group)
        self.voltage_button.setMinimumWidth(96)
        apply_secondary_button_style(self.voltage_button)
        self.voltage_button.setToolTip(
            "Select voltage levels. All available levels are selected by default."
        )
        self.voltage_menu = QtWidgets.QMenu(self.voltage_button)
        self.voltage_button.setMenu(self.voltage_menu)
        project_layout.addWidget(self.voltage_button)

        self._add_top_bar_divider(project_layout, self.project_controls_group)
        project_layout.addWidget(make_section_label("Envelopes:", self.project_controls_group))
        self.event_checks: dict[str, QtWidgets.QCheckBox] = {}
        for event in DEFAULT_EVENTS:
            check = QtWidgets.QCheckBox(event, self.project_controls_group)
            check.toggled.connect(self._on_global_selection_changed)
            self.event_checks[event] = check
            project_layout.addWidget(check)

        self._add_top_bar_divider(project_layout, self.project_controls_group)
        project_layout.addWidget(make_section_label("Analysis:", self.project_controls_group))
        self.rms_checkbox = QtWidgets.QCheckBox(self.project_controls_group)
        self.rms_checkbox.setObjectName("rmsAnalysisCheckbox")
        self.rms_checkbox.setToolTip(
            "Enable project-specific RMS voltage analysis. The state is saved per project."
        )
        self.rms_checkbox.toggled.connect(self._on_global_selection_changed)
        project_layout.addWidget(self.rms_checkbox)
        self.rms_button = QtWidgets.QPushButton("RMS", self.project_controls_group)
        self.rms_button.setMinimumWidth(52)
        apply_secondary_button_style(self.rms_button)
        self.rms_button.setToolTip("Select RMS quantity and MM elements for the current project.")
        self.rms_menu = QtWidgets.QMenu(self.rms_button)
        self.rms_button.setMenu(self.rms_menu)
        self.rms_quantity_checks: dict[str, QtWidgets.QCheckBox] = {}
        self.rms_real_checkbox: QtWidgets.QCheckBox | None = None
        self.rms_element_checks: dict[str, QtWidgets.QCheckBox] = {}
        self.rms_switching_time_list: QtWidgets.QListWidget | None = None
        self.rms_switching_time_all_check: QtWidgets.QCheckBox | None = None
        self.rms_switching_time_mode = rms_analysis.RMS_SWITCHING_TIME_MODE_ALL
        self.rms_switching_time_start_edit: QtWidgets.QLineEdit | None = None
        self.rms_switching_time_end_edit: QtWidgets.QLineEdit | None = None
        self.rms_popup_content: _RMSPopupContent | None = None
        self.rms_popup_scroll: QtWidgets.QScrollArea | None = None
        project_layout.addWidget(self.rms_button)
        resonance_short_labels = {
            "Post_Event_Stress": "Stress",
            "Late_Growth": "Late",
            "No_Settle_Growth": "No-settle",
        }
        self.resonance_checkboxes: dict[str, QtWidgets.QCheckBox] = {}
        for check_name in DEFAULT_RESONANCE_CHECKS:
            check = QtWidgets.QCheckBox(
                resonance_short_labels.get(check_name, check_name),
                self.project_controls_group,
            )
            check.setToolTip(resonance_checks.CHECK_DEFINITIONS[check_name]["label"])
            check.toggled.connect(self._on_global_selection_changed)
            self.resonance_checkboxes[check_name] = check
            project_layout.addWidget(check)
        self.sustained_sdpf_checkbox = QtWidgets.QCheckBox(
            "SDPF",
            self.project_controls_group,
        )
        self.sustained_sdpf_checkbox.setToolTip("Sustained SDPF Stress")
        self.sustained_sdpf_checkbox.toggled.connect(self._on_global_selection_changed)
        project_layout.addWidget(self.sustained_sdpf_checkbox)
        project_layout.addStretch(1)

        self.action_group = QtWidgets.QGroupBox("Actions", bar)
        self.action_group.setObjectName("actionGroup")
        action_layout = QtWidgets.QHBoxLayout(self.action_group)
        action_layout.setContentsMargins(8, 5, 8, 5)
        action_layout.setSpacing(6)
        layout.addWidget(self.action_group)

        self.scan_dashboard_figures_button = QtWidgets.QPushButton(
            "Scan figures",
            self.action_group,
        )
        self.scan_dashboard_figures_button.setMinimumWidth(106)
        apply_secondary_button_style(self.scan_dashboard_figures_button)
        self.scan_dashboard_figures_button.setToolTip(
            "Read dashboard chart names from existing dashboard files without refreshing Excel data."
        )
        self.scan_dashboard_figures_button.clicked.connect(self.scan_dashboard_figures)
        action_layout.addWidget(self.scan_dashboard_figures_button)

        self.refresh_dashboards_button = QtWidgets.QPushButton(
            "Dashboards update",
            self.action_group,
        )
        self.refresh_dashboards_button.setMinimumWidth(148)
        apply_choice_button_style(self.refresh_dashboards_button)
        self.refresh_dashboards_button.setToolTip(
            "Refresh dashboard workbook data in Excel, then scan available dashboard figures."
        )
        self.refresh_dashboards_button.clicked.connect(self.refresh_dashboards)
        action_layout.addWidget(self.refresh_dashboards_button)

        self.run_full_button = QtWidgets.QPushButton("Run analysis", self.action_group)
        self.run_full_button.setMinimumWidth(116)
        apply_run_button_style(self.run_full_button)
        self.run_full_button.setToolTip(
            "Build envelopes, create plot batches, render plots, and build reports. Dashboards are not updated."
        )
        self.run_full_button.clicked.connect(self.run_full_analysis)
        action_layout.addWidget(self.run_full_button)

        self.build_reports_button = QtWidgets.QPushButton(
            "Rebuild reports",
            self.action_group,
        )
        self.build_reports_button.setMinimumWidth(128)
        apply_choice_button_style(self.build_reports_button)
        self.build_reports_button.setToolTip(
            "Create DOCX reports only. This does not run envelopes, batches, plots, or dashboard update."
        )
        self.build_reports_button.clicked.connect(self.build_reports_only)
        action_layout.addWidget(self.build_reports_button)

        self.stop_button = QtWidgets.QPushButton("Stop", self.action_group)
        self.stop_button.setMinimumWidth(66)
        apply_stop_button_style(self.stop_button)
        self.stop_button.setEnabled(False)
        self.stop_button.setToolTip("Stop after the current file or Excel operation finishes.")
        self.stop_button.clicked.connect(self.stop_current_task)
        action_layout.addWidget(self.stop_button)

        return bar

    def _build_projects_panel(self, parent: QtWidgets.QWidget) -> QtWidgets.QWidget:
        panel = self._panel(parent)
        panel.setMinimumWidth(360)
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.addWidget(make_section_label("Projects to Analyse", panel))

        controls = QtWidgets.QHBoxLayout()
        self.add_project_button = QtWidgets.QPushButton("Add", panel)
        self.delete_project_button = QtWidgets.QPushButton("Delete", panel)
        self.select_all_projects_button = QtWidgets.QPushButton("All", panel)
        self.select_no_projects_button = QtWidgets.QPushButton("None", panel)
        for button in (
            self.add_project_button,
            self.delete_project_button,
            self.select_all_projects_button,
            self.select_no_projects_button,
        ):
            apply_secondary_button_style(button)
            controls.addWidget(button)
        layout.addLayout(controls)

        self.project_tree = QtWidgets.QTreeWidget(panel)
        self.project_tree.setObjectName("projectTree")
        self.project_tree.setHeaderLabels(["Project", "Status"])
        self.project_tree.setRootIsDecorated(False)
        self.project_tree.setAlternatingRowColors(True)
        self.project_tree.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.SingleSelection
        )
        self.project_tree.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.project_tree.setMinimumWidth(340)
        self.project_tree.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        project_header = self.project_tree.header()
        project_header.setStretchLastSection(False)
        project_header.setMinimumSectionSize(90)
        project_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        project_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Interactive)
        self.project_tree.setColumnWidth(1, 170)
        self.project_tree.itemChanged.connect(self._on_project_item_changed)
        self.project_tree.currentItemChanged.connect(self._on_project_selection_changed)
        self.project_tree.itemDoubleClicked.connect(self._handle_project_tree_double_click)

        layout.addWidget(self.project_tree, 1)

        session_controls = QtWidgets.QHBoxLayout()
        self.save_session_button = QtWidgets.QPushButton("Save session", panel)
        self.load_session_button = QtWidgets.QPushButton("Load session", panel)
        self.clear_session_button = QtWidgets.QPushButton("Clear session", panel)
        apply_secondary_button_style(self.save_session_button)
        apply_secondary_button_style(self.load_session_button)
        apply_secondary_button_style(self.clear_session_button)
        session_controls.addWidget(self.save_session_button)
        session_controls.addWidget(self.load_session_button)
        session_controls.addWidget(self.clear_session_button)
        layout.addLayout(session_controls)

        self.add_project_button.clicked.connect(self.add_project)
        self.delete_project_button.clicked.connect(self.delete_selected_projects)
        self.select_all_projects_button.clicked.connect(lambda: self._set_all_projects(True))
        self.select_no_projects_button.clicked.connect(lambda: self._set_all_projects(False))
        self.save_session_button.clicked.connect(self.save_session_as)
        self.load_session_button.clicked.connect(self.load_session_from_file)
        self.clear_session_button.clicked.connect(self.clear_session)
        return panel

    def _build_project_exclusions_panel(self, parent: QtWidgets.QWidget) -> QtWidgets.QWidget:
        box = QtWidgets.QGroupBox("Project Exclusions", parent)
        layout = QtWidgets.QVBoxLayout(box)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)
        self.project_exclusion_label = make_muted_label("Select a project.", box)
        layout.addWidget(self.project_exclusion_label)

        self.exclusion_tabs = QtWidgets.QTabWidget(box)
        tabs = self.exclusion_tabs

        manual_tab = QtWidgets.QWidget(tabs)
        manual_layout = QtWidgets.QVBoxLayout(manual_tab)
        manual_layout.setContentsMargins(6, 6, 6, 6)
        self.manual_exclusion_table = QtWidgets.QTableWidget(0, 4, manual_tab)
        self._configure_exclusion_table(
            self.manual_exclusion_table,
            ["Apply", "Case", "Run", "Bus"],
            editable=True,
        )
        self.manual_exclusion_table.horizontalHeaderItem(2).setToolTip(
            "One run or a comma-, semicolon-, or newline-separated run list."
        )
        self.manual_exclusion_table.horizontalHeaderItem(3).setToolTip(
            "One bus or a comma-, semicolon-, or newline-separated bus list."
        )
        manual_header = self.manual_exclusion_table.horizontalHeader()
        manual_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        manual_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Fixed)
        manual_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.manual_exclusion_table.setColumnWidth(2, 64)
        self.manual_exclusion_table.itemChanged.connect(self._on_manual_exclusion_table_changed)
        self._enable_table_clipboard(self.manual_exclusion_table, paste=True)
        manual_layout.addWidget(self.manual_exclusion_table)
        manual_buttons = QtWidgets.QHBoxLayout()
        self.add_manual_exclusion_button = QtWidgets.QPushButton("Add", manual_tab)
        self.delete_manual_exclusion_button = QtWidgets.QPushButton("Delete", manual_tab)
        apply_secondary_button_style(self.add_manual_exclusion_button)
        apply_secondary_button_style(self.delete_manual_exclusion_button)
        self.add_manual_exclusion_button.clicked.connect(self._add_manual_exclusion_row)
        self.delete_manual_exclusion_button.clicked.connect(self._delete_manual_exclusion_rows)
        manual_buttons.addWidget(self.add_manual_exclusion_button)
        manual_buttons.addWidget(self.delete_manual_exclusion_button)
        manual_buttons.addStretch(1)
        self._add_apply_buttons(
            manual_buttons,
            manual_tab,
            self.manual_exclusion_table,
            "manual exclusion",
        )
        manual_layout.addLayout(manual_buttons)
        tabs.addTab(manual_tab, "Manual")

        self.nonconv_tab = QtWidgets.QWidget(tabs)
        nonconv_layout = QtWidgets.QVBoxLayout(self.nonconv_tab)
        nonconv_layout.setContentsMargins(6, 6, 6, 6)
        self.nonconv_proposal_table = QtWidgets.QTableWidget(0, 6, self.nonconv_tab)
        self._configure_exclusion_table(
            self.nonconv_proposal_table,
            ["Apply", "Case", "Run", "Fault", "Signal", "Reason"],
        )
        nonconv_header = self.nonconv_proposal_table.horizontalHeader()
        nonconv_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Interactive)
        nonconv_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Fixed)
        nonconv_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Fixed)
        nonconv_header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Interactive)
        nonconv_header.setSectionResizeMode(5, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.nonconv_proposal_table.setColumnWidth(1, 150)
        self.nonconv_proposal_table.setColumnWidth(2, 54)
        self.nonconv_proposal_table.setColumnWidth(3, 70)
        self.nonconv_proposal_table.setColumnWidth(4, 110)
        self.nonconv_proposal_table.itemChanged.connect(self._on_nonconv_table_changed)
        self._enable_table_clipboard(self.nonconv_proposal_table)
        nonconv_layout.addWidget(self.nonconv_proposal_table)
        nonconv_buttons = QtWidgets.QHBoxLayout()
        nonconv_buttons.addStretch(1)
        self._add_apply_buttons(
            nonconv_buttons,
            self.nonconv_tab,
            self.nonconv_proposal_table,
            "non-convergent exclusion",
        )
        nonconv_layout.addLayout(nonconv_buttons)
        tabs.addTab(self.nonconv_tab, "NonConv")

        self.high_voltage_tab = QtWidgets.QWidget(tabs)
        high_layout = QtWidgets.QVBoxLayout(self.high_voltage_tab)
        high_layout.setContentsMargins(6, 6, 6, 6)
        self.high_voltage_proposal_table = QtWidgets.QTableWidget(0, 10, self.high_voltage_tab)
        self._configure_exclusion_table(
            self.high_voltage_proposal_table,
            ["Apply", "kV", "Case", "Run", "Fault", "Bus", "Max", "Limit", "Signal", "Source"],
        )
        high_header = self.high_voltage_proposal_table.horizontalHeader()
        high_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Fixed)
        high_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Interactive)
        high_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Fixed)
        high_header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Interactive)
        high_header.setSectionResizeMode(5, QtWidgets.QHeaderView.ResizeMode.Stretch)
        high_header.setSectionResizeMode(6, QtWidgets.QHeaderView.ResizeMode.Fixed)
        high_header.setSectionResizeMode(7, QtWidgets.QHeaderView.ResizeMode.Fixed)
        high_header.setSectionResizeMode(8, QtWidgets.QHeaderView.ResizeMode.Interactive)
        high_header.setSectionResizeMode(9, QtWidgets.QHeaderView.ResizeMode.Fixed)
        self.high_voltage_proposal_table.setColumnWidth(1, 52)
        self.high_voltage_proposal_table.setColumnWidth(2, 150)
        self.high_voltage_proposal_table.setColumnWidth(3, 54)
        self.high_voltage_proposal_table.setColumnWidth(4, 90)
        self.high_voltage_proposal_table.setColumnWidth(6, 82)
        self.high_voltage_proposal_table.setColumnWidth(7, 82)
        self.high_voltage_proposal_table.setColumnWidth(8, 112)
        self.high_voltage_proposal_table.setColumnWidth(9, 82)
        self.high_voltage_proposal_table.itemChanged.connect(self._on_high_voltage_table_changed)
        self._enable_table_clipboard(self.high_voltage_proposal_table)
        high_layout.addWidget(self.high_voltage_proposal_table)
        high_buttons = QtWidgets.QHBoxLayout()
        high_buttons.addStretch(1)
        self._add_apply_buttons(
            high_buttons,
            self.high_voltage_tab,
            self.high_voltage_proposal_table,
            "high-voltage exclusion",
        )
        high_layout.addLayout(high_buttons)
        tabs.addTab(self.high_voltage_tab, "High Voltage")

        layout.addWidget(tabs)
        return box

    def _configure_exclusion_table(
        self,
        table: QtWidgets.QTableWidget,
        headers: list[str],
        *,
        editable: bool = False,
    ) -> None:
        table.setHorizontalHeaderLabels(headers)
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(
            QtWidgets.QAbstractItemView.EditTrigger.AllEditTriggers
            if editable
            else QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers
        )
        table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        table.setColumnWidth(0, 56)

    def _add_apply_buttons(
        self,
        layout: QtWidgets.QHBoxLayout,
        parent: QtWidgets.QWidget,
        table: QtWidgets.QTableWidget,
        row_name: str,
    ) -> None:
        apply_all = QtWidgets.QPushButton("Apply all", parent)
        apply_none = QtWidgets.QPushButton("Apply none", parent)
        apply_all.setToolTip(f"Check every {row_name} row.")
        apply_none.setToolTip(f"Uncheck every {row_name} row.")
        apply_secondary_button_style(apply_all)
        apply_secondary_button_style(apply_none)
        apply_all.clicked.connect(
            lambda _checked=False, target=table: self._set_all_exclusion_rows_checked(
                target,
                True,
            )
        )
        apply_none.clicked.connect(
            lambda _checked=False, target=table: self._set_all_exclusion_rows_checked(
                target,
                False,
            )
        )
        layout.addWidget(apply_all)
        layout.addWidget(apply_none)

    def _build_scopes_panel(self, parent: QtWidgets.QWidget) -> QtWidgets.QWidget:
        panel = self._panel(parent)
        panel.setMinimumWidth(460)
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.addWidget(make_section_label("Scopes", panel))
        layout.addWidget(
            make_muted_label("Scopes are token filters. Voltages and events are global.", panel)
        )

        self.scope_list = QtWidgets.QListWidget(panel)
        self.scope_list.itemChanged.connect(self._on_scope_item_changed)
        self.scope_list.currentItemChanged.connect(lambda _new, _old: self.update_preview())
        self.scope_list.itemDoubleClicked.connect(self.rename_selected_scope)
        self.scope_list.setToolTip("Double-click a scope to rename it.")
        layout.addWidget(self.scope_list, 1)

        self.scope_tokens_edit = QtWidgets.QLineEdit(panel)
        self.scope_tokens_edit.setPlaceholderText("Tokens, for example: C25, C23")
        layout.addWidget(self.scope_tokens_edit)

        scope_controls = QtWidgets.QHBoxLayout()
        self.add_exclude_scope_button = QtWidgets.QPushButton("Add Exclude", panel)
        self.add_include_scope_button = QtWidgets.QPushButton("Add Include", panel)
        self.delete_scope_button = QtWidgets.QPushButton("Delete", panel)
        for button in (
            self.add_exclude_scope_button,
            self.add_include_scope_button,
            self.delete_scope_button,
        ):
            apply_secondary_button_style(button)
            scope_controls.addWidget(button, 1)
        layout.addLayout(scope_controls)

        advanced = QtWidgets.QGroupBox("Analysis Steps", panel)
        advanced_layout = QtWidgets.QVBoxLayout(advanced)
        top_step_row = QtWidgets.QHBoxLayout()
        self.build_envelopes_button = QtWidgets.QPushButton("Build envelope data/checks", advanced)
        self.rebuild_heatmaps_button = QtWidgets.QPushButton("Rebuild heatmaps", advanced)
        apply_secondary_button_style(self.build_envelopes_button)
        apply_secondary_button_style(self.rebuild_heatmaps_button)
        top_step_row.addWidget(self.build_envelopes_button, 1)
        top_step_row.addWidget(self.rebuild_heatmaps_button, 1)
        advanced_layout.addLayout(top_step_row)
        step_columns = QtWidgets.QHBoxLayout()
        event_steps = QtWidgets.QGroupBox("TOV/SFO/SA", advanced)
        event_layout = QtWidgets.QVBoxLayout(event_steps)
        analysis_steps = QtWidgets.QGroupBox("Analysis", advanced)
        analysis_layout = QtWidgets.QVBoxLayout(analysis_steps)

        self.rebuild_envelope_charts_button = QtWidgets.QPushButton("Rebuild charts", event_steps)
        self.create_event_batches_button = QtWidgets.QPushButton("Create batches", event_steps)
        self.render_event_plots_button = QtWidgets.QPushButton("Render plots", event_steps)
        self.rebuild_analysis_charts_button = QtWidgets.QPushButton("Rebuild charts", analysis_steps)
        self.create_analysis_batches_button = QtWidgets.QPushButton("Create batches", analysis_steps)
        self.render_analysis_plots_button = QtWidgets.QPushButton("Render plots", analysis_steps)
        for button in (self.rebuild_envelope_charts_button, self.create_event_batches_button, self.render_event_plots_button):
            apply_secondary_button_style(button)
            event_layout.addWidget(button)
        for button in (self.rebuild_analysis_charts_button, self.create_analysis_batches_button, self.render_analysis_plots_button):
            apply_secondary_button_style(button)
            analysis_layout.addWidget(button)
        step_columns.addWidget(event_steps)
        step_columns.addWidget(analysis_steps)
        advanced_layout.addLayout(step_columns)

        self.build_envelopes_button.setToolTip("Build voltage envelope data workbooks and selected analysis checks. Existing chart workbooks are not rebuilt.")
        self.rebuild_heatmaps_button.setToolTip("Regenerate Sustained SDPF heatmaps from saved analysis results without rereading waveform files or rebuilding other plots.")
        self.rebuild_envelope_charts_button.setToolTip("Recreate combined envelope chart workbooks from existing envelope workbooks.")
        self.create_event_batches_button.setToolTip("Create SFO/TOV/SA plot batch workbooks from existing envelopes.")
        self.render_event_plots_button.setToolTip("Render SFO/TOV/SA plots from existing event batch workbooks.")
        self.rebuild_analysis_charts_button.setToolTip("Recreate analysis charts inside existing Resonance_Checks.xlsx workbooks.")
        self.create_analysis_batches_button.setToolTip("Create analysis plot batch workbooks from Resonance_Checks.xlsx.")
        self.render_analysis_plots_button.setToolTip("Render analysis plots from existing analysis batch workbooks.")
        layout.addWidget(advanced)

        self.add_exclude_scope_button.clicked.connect(lambda: self.add_scope("exclude"))
        self.add_include_scope_button.clicked.connect(lambda: self.add_scope("include"))
        self.delete_scope_button.clicked.connect(self.delete_selected_scope)
        self.build_envelopes_button.clicked.connect(self.build_envelopes_only)
        self.rebuild_heatmaps_button.clicked.connect(self.rebuild_heatmaps_only)
        self.rebuild_envelope_charts_button.clicked.connect(self.rebuild_envelope_charts_only)
        self.create_event_batches_button.clicked.connect(self.create_event_batches_only)
        self.render_event_plots_button.clicked.connect(self.render_event_plots_only)
        self.rebuild_analysis_charts_button.clicked.connect(self.rebuild_analysis_charts_only)
        self.create_analysis_batches_button.clicked.connect(self.create_analysis_batches_only)
        self.render_analysis_plots_button.clicked.connect(self.render_analysis_plots_only)
        return panel

    def _build_preview_panel(self, parent: QtWidgets.QWidget) -> QtWidgets.QWidget:
        panel = self._panel(parent)
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.addWidget(make_section_label("Preview and Run Log", panel))

        self.preview_table = QtWidgets.QTableWidget(panel)
        self.preview_table.setColumnCount(5)
        self.preview_table.setHorizontalHeaderLabels(
            ["Project", "Scope", "Cases", "Outputs", "Warnings"]
        )
        preview_header = self.preview_table.horizontalHeader()
        preview_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Interactive)
        preview_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Fixed)
        preview_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Fixed)
        preview_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        preview_header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.preview_table.setColumnWidth(0, 160)
        self.preview_table.setColumnWidth(1, 64)
        self.preview_table.setColumnWidth(2, 62)
        self.preview_table.setWordWrap(False)
        self.preview_table.setTextElideMode(QtCore.Qt.TextElideMode.ElideMiddle)
        self.preview_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview_table.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._enable_table_clipboard(self.preview_table)
        layout.addWidget(self.preview_table, 2)

        dashboard_header = QtWidgets.QHBoxLayout()
        self.dashboard_figure_header = make_section_label("Dashboard Figures", panel)
        dashboard_header.addWidget(self.dashboard_figure_header)
        self.dashboard_figure_mode_indicator = make_muted_label("[ ] Local", panel)
        dashboard_header.addWidget(self.dashboard_figure_mode_indicator)
        dashboard_header.addStretch(1)
        self.dashboard_figure_apply_all_checkbox = QtWidgets.QCheckBox("Shared", panel)
        self.dashboard_figure_apply_all_checkbox.setChecked(
            bool(self.session.dashboard_figure_apply_to_all)
        )
        self.dashboard_figure_apply_all_checkbox.setToolTip(
            "Use one figure selection for all checked projects."
        )
        self.dashboard_figure_apply_all_checkbox.toggled.connect(
            self._on_dashboard_figure_apply_all_changed
        )
        dashboard_header.addWidget(self.dashboard_figure_apply_all_checkbox)
        layout.addLayout(dashboard_header)
        layout.addWidget(
            make_muted_label(
                "Select figures to include in reports.",
                panel,
            )
        )
        self.dashboard_figure_list = QtWidgets.QListWidget(panel)
        self.dashboard_figure_list.itemChanged.connect(self._on_dashboard_figure_item_changed)
        layout.addWidget(self.dashboard_figure_list, 1)

        layout.addWidget(make_section_label("Log", panel))
        self.log_edit = QtWidgets.QPlainTextEdit(panel)
        self.log_edit.setReadOnly(True)
        layout.addWidget(self.log_edit, 1)
        return panel

    def _load_session_to_ui(self) -> None:
        self._clear_project_ui_caches()
        was_loading = self._loading
        self._loading = True
        try:
            self._set_voltage_options(self.session.voltages or DEFAULT_VOLTAGES, self.session.voltages)
            for voltage, check in self.voltage_checks.items():
                check.setChecked(voltage in self.session.voltages)
            for event, check in self.event_checks.items():
                check.setChecked(event in self.session.events)
            for check_name, check in self.resonance_checkboxes.items():
                check.setChecked(check_name in self.session.resonance_enabled_checks)
            self.sustained_sdpf_checkbox.setChecked(bool(self.session.sustained_sdpf_enabled))
            self.dashboard_figure_apply_all_checkbox.setChecked(
                bool(self.session.dashboard_figure_apply_to_all)
            )
            self._update_dashboard_figure_header()
            self._reload_project_tree()
            self._reload_scope_list()
            self._reload_project_exclusions()
            self._load_project_analysis_options(
                self._current_project_path(),
                load_catalog=False,
            )
            self._update_project_header()
            self._update_dashboard_figure_mode_indicator()
        finally:
            self._loading = was_loading

    def open_settings_dialog(self, initial_tab: str | None = None) -> None:
        from results_analysis_app.settings_dialog import edit_settings

        edit_settings(self, initial_tab)


    def _set_voltage_options(
        self,
        voltages: Iterable[str],
        selected: Iterable[str] | None = None,
    ) -> None:
        options = self._sorted_voltages(voltages)
        if not options:
            options = list(DEFAULT_VOLTAGES)
        selected_values = set(selected if selected is not None else self.session.voltages)
        if not selected_values:
            selected_values = set(options)

        was_loading = self._loading
        self._loading = True
        try:
            self.voltage_menu.clear()
            self.all_voltages_check = QtWidgets.QCheckBox("All voltages")
            self.all_voltages_check.setTristate(True)
            self.all_voltages_check.setToolTip(
                "Select or clear all available voltage levels."
            )
            self.all_voltages_check.stateChanged.connect(self._on_all_voltages_changed)
            self.voltage_checks = {}
            for voltage in options:
                check = _CtrlSelectableCheckBox(voltage)
                check.setChecked(voltage in selected_values)
                check.selection_requested.connect(self._on_voltage_selection_requested)
                check.toggled.connect(self._on_global_selection_changed)
                check.setToolTip(
                    "Click to select only this voltage; hold Ctrl while clicking to add or remove it."
                )
                self.voltage_checks[voltage] = check
            self.voltage_popup_content = _VoltagePopupContent(
                self.all_voltages_check,
                self.voltage_checks.values(),
            )
            self.voltage_popup_scroll = QtWidgets.QScrollArea(self.voltage_menu)
            self.voltage_popup_scroll.setObjectName("voltagePopupScroll")
            self.voltage_popup_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            self.voltage_popup_scroll.setWidgetResizable(True)
            self.voltage_popup_scroll.setHorizontalScrollBarPolicy(
                QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            )
            self.voltage_popup_scroll.setVerticalScrollBarPolicy(
                QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded
            )
            self.voltage_popup_scroll.setFixedWidth(170)
            self.voltage_popup_scroll.setMaximumHeight(260)
            self.voltage_popup_scroll.setWidget(self.voltage_popup_content)
            popup_height = self.voltage_popup_content.sizeHint().height() + 2
            self.voltage_popup_scroll.setFixedHeight(min(260, max(1, popup_height)))
            popup_action = QtWidgets.QWidgetAction(self.voltage_menu)
            popup_action.setDefaultWidget(self.voltage_popup_scroll)
            self.voltage_menu.addAction(popup_action)
            self._update_voltage_selector_state()
        finally:
            self._loading = was_loading
        if not self._loading:
            self._sync_global_selections_from_ui()

    def _load_project_analysis_options(
        self,
        project_path: str | None,
        *,
        load_catalog: bool = False,
    ) -> None:
        """Load project-scoped analysis and RMS choices without changing legacy sessions."""
        selected_analysis = set(self._analysis_selection_for_project(project_path))
        has_project_selection = bool(
            project_path and project_path in self.session.analysis_enabled_by_project
        )
        was_loading = self._loading
        self._loading = True
        try:
            for check_name, check in self.resonance_checkboxes.items():
                check.setChecked(check_name in selected_analysis)
            self.sustained_sdpf_checkbox.setChecked("Sustained_SDPF" in selected_analysis)
            rms_settings = rms_analysis.normalize_rms_settings(
                self.session.rms_settings_by_project.get(project_path or "")
            )
            self._set_rms_options(
                project_path,
                rms_settings,
                load_catalog=load_catalog,
            )
            self.rms_checkbox.setChecked(
                bool(rms_settings["enabled"])
            )
            for quantity, check in self.rms_quantity_checks.items():
                check.setChecked(quantity in rms_settings["quantities"])
            selected_elements = {item.casefold() for item in rms_settings["elements"]}
            for element, check in self.rms_element_checks.items():
                check.setChecked(element.casefold() in selected_elements)
            self._update_rms_selector_state()
            if has_project_selection:
                self.session.resonance_enabled_checks = [
                    check_name
                    for check_name in DEFAULT_RESONANCE_CHECKS
                    if check_name in selected_analysis
                ]
                self.session.sustained_sdpf_enabled = (
                    "Sustained_SDPF" in selected_analysis
                )
        finally:
            self._loading = was_loading
        if not load_catalog:
            self._ensure_rms_catalog_loaded(project_path)

    def _analysis_selection_for_project(self, project_path: str | None) -> list[str]:
        if project_path and project_path in self.session.analysis_enabled_by_project:
            return list(self.session.analysis_enabled_by_project[project_path])
        return [
            *self.session.resonance_enabled_checks,
            *(("Sustained_SDPF",) if self.session.sustained_sdpf_enabled else ()),
            *(("RMS",) if self.session.rms_settings_by_project.get(project_path or "", {}).get("enabled") else ()),
        ]

    def _analysis_settings_by_project(
        self,
        project_paths: Iterable[str],
    ) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
        """Build the shared numeric settings with project-specific enables."""
        base_resonance = self._resonance_settings()
        base_sustained = self._sustained_sdpf_settings()
        resonance_by_project: dict[str, dict[str, object]] = {}
        sustained_by_project: dict[str, dict[str, object]] = {}
        for raw_path in project_paths:
            project_path = str(Path(raw_path).resolve())
            selected = set(self._analysis_selection_for_project(project_path))
            resonance = dict(base_resonance)
            resonance["enabled_checks"] = [
                check_name
                for check_name in DEFAULT_RESONANCE_CHECKS
                if check_name in selected
            ]
            sustained = dict(base_sustained)
            sustained["enabled"] = "Sustained_SDPF" in selected
            resonance_by_project[project_path] = resonance
            sustained_by_project[project_path] = sustained
        return resonance_by_project, sustained_by_project

    def _set_rms_options(
        self,
        project_path: str | None,
        rms_settings: Mapping[str, Any] | None = None,
        *,
        load_catalog: bool = True,
    ) -> None:
        self.rms_menu.clear()
        self.rms_quantity_checks = {}
        self.rms_real_checkbox = None
        self.rms_element_checks = {}
        self.rms_switching_time_list = None
        self.rms_switching_time_all_check = None
        self.rms_switching_time_mode = rms_analysis.RMS_SWITCHING_TIME_MODE_ALL
        self.rms_switching_time_start_edit = None
        self.rms_switching_time_end_edit = None
        self.rms_popup_content = None
        self.rms_popup_scroll = None
        parsed_settings = rms_analysis.normalize_rms_settings(rms_settings)
        elements: list[str] = []
        switching_times: list[float] = []
        switch_type = "None"
        scan_available = False
        if project_path:
            scan = self._selected_scan(project_path)
            if scan is not None:
                scan_available = True
                switch_type = getattr(scan, "switch_type", "None") or "None"
            if scan_available:
                try:
                    normalized_path = str(Path(project_path).resolve())
                    catalog_context = self._mm_catalog_context_by_project.get(normalized_path)
                    if load_catalog:
                        catalog = self._load_mm_catalog_for_project(project_path)
                    elif (
                        catalog_context is not None
                        and catalog_context.mm_results_are_current()
                    ):
                        catalog = catalog_context.catalog
                    else:
                        catalog = None
                    if catalog is not None:
                        source_key = (id(catalog.mm_elements), id(catalog.mm_results))
                        cached_values = self._rms_selector_values_by_project.get(normalized_path)
                        if cached_values is not None and cached_values[0] == source_key:
                            elements = cached_values[1]
                            switching_times = cached_values[2]
                        else:
                            elements = sorted(
                                {
                                    str(record.element_name).strip()
                                    for record in catalog.mm_elements
                                    if str(record.element_name).strip()
                                },
                                key=str.casefold,
                            )
                            switching_times = rms_analysis.available_switching_times(
                                catalog.mm_results,
                                rms_analysis.available_mm_row_keys(catalog.mm_elements),
                            )
                            self._rms_selector_values_by_project[normalized_path] = (
                                source_key,
                                elements,
                                switching_times,
                            )
                except (OSError, ValueError, TypeError) as exc:
                    self.log(f"RMS MM catalog unavailable for {Path(project_path).name}: {exc}")
        mode = (
            rms_analysis.switching_time_mode_for_type(switch_type)
            if scan_available
            else rms_analysis.RMS_SWITCHING_TIME_MODE_ALL
        )
        self.rms_switching_time_mode = mode
        quantity_checks = []
        for quantity in rms_analysis.RMS_QUANTITIES:
            check = QtWidgets.QCheckBox(quantity)
            check.toggled.connect(self._on_global_selection_changed)
            self.rms_quantity_checks[quantity] = check
            quantity_checks.append(check)
        self.rms_real_checkbox = QtWidgets.QCheckBox("Real RMS")
        self.rms_real_checkbox.setObjectName("rmsRealCheckbox")
        self.rms_real_checkbox.setToolTip(
            "Compute RMS from instantaneous LGp/LLp waveforms using the creator's RVC method."
        )
        self.rms_real_checkbox.setChecked(bool(parsed_settings["real_rms"]))
        self.rms_real_checkbox.toggled.connect(self._on_global_selection_changed)
        for element in elements:
            check = QtWidgets.QCheckBox(element)
            check.toggled.connect(self._on_global_selection_changed)
            self.rms_element_checks[element] = check
        switching_time_all_check: QtWidgets.QCheckBox | None = None
        switching_time_list: QtWidgets.QListWidget | None = None
        if mode == rms_analysis.RMS_SWITCHING_TIME_MODE_DISCRETE:
            persisted_mode = parsed_settings["switching_time_mode"]
            persisted_times = parsed_settings["switching_times"]
            selected_times = (
                persisted_times
                if persisted_mode == rms_analysis.RMS_SWITCHING_TIME_MODE_DISCRETE
                else switching_times
            )
            if switching_times:
                switching_time_list = QtWidgets.QListWidget()
                switching_time_list.setObjectName("rmsSwitchingTimeList")
                switching_time_list.setSelectionMode(
                    QtWidgets.QAbstractItemView.SelectionMode.NoSelection
                )
                switching_time_list.setAlternatingRowColors(True)
                switching_time_list.setToolTip(
                    "Click a time to select only it; hold Ctrl while clicking to add or remove times."
                )
                for switching_time in switching_times:
                    item = QtWidgets.QListWidgetItem(f"{switching_time:g} s")
                    item.setFlags(
                        item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable
                    )
                    item.setCheckState(
                        QtCore.Qt.CheckState.Checked
                        if any(
                            abs(switching_time - selected) <= rms_analysis.RMS_TIME_EPSILON_S
                            for selected in selected_times
                        )
                        else QtCore.Qt.CheckState.Unchecked
                    )
                    item.setData(USER_ROLE_RMS_SWITCHING_TIME, float(switching_time))
                    switching_time_list.addItem(item)
                delegate = _RMSCheckListDelegate(switching_time_list)
                delegate.selection_requested.connect(
                    self._on_rms_switching_time_selection_requested
                )
                switching_time_list.setItemDelegate(delegate)
                self.rms_switching_time_list = switching_time_list
                switching_time_all_check = QtWidgets.QCheckBox("All switching times")
                switching_time_all_check.setObjectName("rmsSwitchingTimeAll")
                switching_time_all_check.setTristate(True)
                switching_time_all_check.setToolTip(
                    "Select or clear every available switching time."
                )
                self.rms_switching_time_all_check = switching_time_all_check
                self._update_rms_switching_time_selector_state()
                switching_time_all_check.stateChanged.connect(
                    self._on_all_rms_switching_times_changed
                )
        else:
            self.rms_switching_time_start_edit = QtWidgets.QLineEdit()
            self.rms_switching_time_start_edit.setObjectName("rmsSwitchingTimeStart")
            self.rms_switching_time_start_edit.setPlaceholderText("Start")
            self.rms_switching_time_end_edit = QtWidgets.QLineEdit()
            self.rms_switching_time_end_edit.setObjectName("rmsSwitchingTimeEnd")
            self.rms_switching_time_end_edit.setPlaceholderText("End")
            validator = QtGui.QDoubleValidator(self)
            validator.setNotation(QtGui.QDoubleValidator.Notation.StandardNotation)
            self.rms_switching_time_start_edit.setValidator(validator)
            self.rms_switching_time_end_edit.setValidator(validator)
            for edit in (
                self.rms_switching_time_start_edit,
                self.rms_switching_time_end_edit,
            ):
                edit.setMinimumWidth(90)
                edit.textChanged.connect(self._on_global_selection_changed)
            if switching_times:
                default_start = switching_times[0]
                default_end = switching_times[-1]
            else:
                default_start = default_end = None
            if parsed_settings["switching_time_mode"] == rms_analysis.RMS_SWITCHING_TIME_MODE_RANGE:
                start = parsed_settings["switching_time_start_s"]
                end = parsed_settings["switching_time_end_s"]
                if start is not None:
                    default_start = start
                if end is not None:
                    default_end = end
            if default_start is not None:
                self.rms_switching_time_start_edit.setText(f"{default_start:g}")
            if default_end is not None:
                self.rms_switching_time_end_edit.setText(f"{default_end:g}")
        self.rms_popup_content = _RMSPopupContent(
            quantity_checks,
            self.rms_real_checkbox,
            self.rms_element_checks.values(),
            switching_time_all_check=switching_time_all_check,
            switching_time_list=switching_time_list,
            switching_time_start_edit=self.rms_switching_time_start_edit,
            switching_time_end_edit=self.rms_switching_time_end_edit,
        )
        self.rms_popup_scroll = QtWidgets.QScrollArea(self.rms_menu)
        self.rms_popup_scroll.setObjectName("rmsPopupScroll")
        self.rms_popup_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.rms_popup_scroll.setWidgetResizable(True)
        self.rms_popup_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rms_popup_scroll.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.rms_popup_scroll.setFixedWidth(440)
        self.rms_popup_scroll.setMaximumHeight(320)
        self.rms_popup_scroll.setWidget(self.rms_popup_content)
        popup_height = self.rms_popup_content.sizeHint().height() + 2
        self.rms_popup_scroll.setFixedHeight(min(320, max(1, popup_height)))
        popup_action = QtWidgets.QWidgetAction(self.rms_menu)
        popup_action.setDefaultWidget(self.rms_popup_scroll)
        self.rms_menu.addAction(popup_action)

    def _load_mm_catalog_for_project(self, project_path: str):
        normalized = str(Path(project_path).resolve())
        catalog_context = self._mm_catalog_context_by_project.get(normalized)
        if (
            catalog_context is None
            or not catalog_context.mm_results_are_current()
        ):
            catalog_context = analysis_engine.load_plotter_catalog(
                Path(normalized),
                pni_case_mode=self.session.pni_case_mode_enabled_by_project.get(
                    normalized, False
                ),
            )
            self._mm_catalog_context_by_project[normalized] = catalog_context
        return catalog_context.catalog

    def _ensure_rms_catalog_loaded(self, project_path: str | None) -> None:
        """Load the current project's RMS catalog without blocking the UI."""
        if not project_path:
            return
        normalized = str(Path(project_path).resolve())
        scan = self.project_scans.get(normalized)
        if scan is None:
            return
        mm_path = Path(normalized) / "Results" / "MM results.csv"
        if not mm_path.is_file():
            return
        catalog_context = self._mm_catalog_context_by_project.get(normalized)
        if (
            catalog_context is not None
            and catalog_context.mm_results_are_current()
        ):
            return
        existing = self._rms_catalog_workers.get(normalized)
        if existing is not None and existing[0].isRunning():
            return

        cancel_token = CancelToken()

        def work(_log, cancel):
            return analysis_engine.load_plotter_catalog(
                Path(normalized),
                check_cancel=cancel.throw_if_cancelled,
                pni_case_mode=self.session.pni_case_mode_enabled_by_project.get(
                    normalized, False
                ),
            )

        worker = BackgroundTask(work, cancel_token, self)
        self._rms_catalog_workers[normalized] = (worker, cancel_token)
        worker.succeeded.connect(
            lambda context, path=normalized, task=worker: self._rms_catalog_loaded(
                path,
                task,
                context,
            )
        )
        worker.failed.connect(
            lambda message, _details, path=normalized, task=worker: self._rms_catalog_failed(
                path,
                task,
                message,
            )
        )
        worker.finished.connect(
            lambda path=normalized, task=worker: self._rms_catalog_worker_finished(
                path,
                task,
            )
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _rms_catalog_loaded(
        self,
        project_path: str,
        worker: BackgroundTask,
        catalog_context: Any,
    ) -> None:
        current = self._rms_catalog_workers.get(project_path)
        if current is None or current[0] is not worker:
            return
        self._mm_catalog_context_by_project[project_path] = catalog_context
        if self._current_project_path() == project_path:
            self._load_project_analysis_options(
                project_path,
                load_catalog=False,
            )
            self._update_rms_selector_state()

    def _rms_catalog_failed(
        self,
        project_path: str,
        worker: BackgroundTask,
        message: str,
    ) -> None:
        current = self._rms_catalog_workers.get(project_path)
        if current is None or current[0] is not worker:
            return
        self.log(f"RMS MM catalog unavailable for {Path(project_path).name}: {message}")
        if self._current_project_path() == project_path:
            self._update_rms_selector_state()

    def _rms_catalog_worker_finished(
        self,
        project_path: str,
        worker: BackgroundTask,
    ) -> None:
        current = self._rms_catalog_workers.get(project_path)
        if current is not None and current[0] is worker:
            self._rms_catalog_workers.pop(project_path, None)
        if self._current_project_path() == project_path:
            self._update_rms_selector_state()
        if self._close_when_idle and self._background_workers_idle():
            QtCore.QTimer.singleShot(0, self.close)

    def _cancel_rms_catalog_workers(
        self,
        project_paths: Iterable[str] | None = None,
    ) -> None:
        paths = (
            set(self._rms_catalog_workers)
            if project_paths is None
            else {str(Path(path).resolve()) for path in project_paths}
        )
        for path in paths:
            entry = self._rms_catalog_workers.get(path)
            if entry is None:
                continue
            worker, cancel_token = self._rms_catalog_workers.pop(path)
            cancel_token.cancel()
            worker.requestInterruption()

    def _rms_catalog_contexts_for_projects(
        self,
        project_paths: Iterable[str],
    ) -> dict[str, Any]:
        return {
            project_path: self._mm_catalog_context_by_project[project_path]
            for project_path in project_paths
            if project_path in self._mm_catalog_context_by_project
        }

    def _update_rms_selector_state(self) -> None:
        project_path = self._current_project_path()
        selected_project_paths = {
            project.path for project in self.session.projects if project.selected
        }
        normalized = str(Path(project_path).resolve()) if project_path else None
        loading = bool(normalized and normalized in self._rms_catalog_workers)
        has_elements = bool(self.rms_element_checks)
        available = bool(
            project_path
            and project_path in selected_project_paths
            and (has_elements or loading)
        )
        self.rms_checkbox.setEnabled(available and has_elements and not loading)
        self.rms_button.setEnabled(available)
        if available and has_elements and project_path is not None:
            rms_settings = rms_analysis.normalize_rms_settings(
                self.session.rms_settings_by_project.get(project_path)
            )
            # RMS enablement is independent from the current element subset.
            # Keep the master checkbox stable while the selector is edited;
            # the analysis path already skips RMS when no elements are chosen.
            desired = bool(rms_settings["enabled"])
            blocker = QtCore.QSignalBlocker(self.rms_checkbox)
            self.rms_checkbox.setChecked(desired)
            del blocker
        elif not available:
            blocker = QtCore.QSignalBlocker(self.rms_checkbox)
            self.rms_checkbox.setChecked(False)
            del blocker
        if loading:
            tooltip = "Loading MM elements for RMS selection."
        elif available:
            tooltip = "Select RMS quantity and MM elements for the current project."
        else:
            tooltip = "Select a project with MM measurement elements to configure RMS."
        self.rms_button.setToolTip(tooltip)

    def _sorted_voltages(self, voltages: Iterable[str]) -> list[str]:
        unique = {str(voltage).strip() for voltage in voltages if str(voltage).strip()}
        return sorted(unique, key=self._voltage_sort_key)

    def _reload_project_tree(self, restore_path: str | None = None) -> None:
        """Rebuild project rows while preserving the active project context."""
        active_path = (
            restore_path
            if restore_path is not None
            else self._current_project_path()
        )
        blocker = QtCore.QSignalBlocker(self.project_tree)
        try:
            self.project_tree.clear()
            for project in self.session.projects:
                item = QtWidgets.QTreeWidgetItem(self.project_tree)
                item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(
                    0,
                    QtCore.Qt.CheckState.Checked
                    if project.selected
                    else QtCore.Qt.CheckState.Unchecked,
                )
                item.setText(0, project.name)
                item.setData(0, USER_ROLE_PATH, project.path)
                status_text = ", ".join(self.session.status_cache.get(project.path, []))
                item.setText(1, status_text)
                item.setToolTip(0, project.path)
                item.setToolTip(1, status_text)
        finally:
            del blocker
        self.project_tree.setColumnWidth(1, 180)
        if self.project_tree.columnWidth(0) < 260:
            self.project_tree.setColumnWidth(0, 260)
        restored = active_path is not None and self._select_project_path(active_path)
        if not restored and self.project_tree.topLevelItemCount():
            fallback = next(
                (
                    self.project_tree.topLevelItem(row)
                    for row in range(self.project_tree.topLevelItemCount())
                    if self.project_tree.topLevelItem(row).checkState(0)
                    == QtCore.Qt.CheckState.Checked
                ),
                self.project_tree.topLevelItem(0),
            )
            self.project_tree.setCurrentItem(fallback)
        self._update_project_selection_visual(self.project_tree.currentItem())
        self._update_project_header()
        self._update_dashboard_figure_header()

    def _update_project_header(self) -> None:
        project_path = self._current_project_path()
        if project_path:
            project_name = Path(project_path).name or project_path
            self.project_controls_group.setTitle(f"Project: {project_name}")
            self.project_controls_group.setToolTip(project_path)
        else:
            self.project_controls_group.setTitle("Project: —")
            self.project_controls_group.setToolTip("")

    def _reload_scope_list(self) -> None:
        self.scope_list.clear()
        for scope in self.session.scopes:
            item = QtWidgets.QListWidgetItem(self._scope_item_text(scope), self.scope_list)
            item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                QtCore.Qt.CheckState.Checked
                if scope.selected
                else QtCore.Qt.CheckState.Unchecked
            )
            item.setData(USER_ROLE_SCOPE_FOLDER, scope.folder)
            item.setToolTip(self._scope_item_text(scope))

    def _scope_item_text(self, scope: ScopeEntry) -> str:
        return f"{scope.name}    [{scope.folder}]    {scope.description}"

    def _sync_global_selections_from_ui(self) -> None:
        self.session.voltages = [
            voltage for voltage, check in self.voltage_checks.items() if check.isChecked()
        ]
        self.session.events = [
            event for event, check in self.event_checks.items() if check.isChecked()
        ]
        self.session.resonance_enabled_checks = [
            check_name
            for check_name, check in self.resonance_checkboxes.items()
            if check.isChecked()
        ]
        self.session.sustained_sdpf_enabled = self.sustained_sdpf_checkbox.isChecked()
        project_path = self._current_project_path()
        if project_path:
            selected_analysis = list(self.session.resonance_enabled_checks)
            if self.sustained_sdpf_checkbox.isChecked():
                selected_analysis.append("Sustained_SDPF")
            if self.rms_checkbox.isChecked():
                selected_analysis.append("RMS")
            self.session.analysis_enabled_by_project[project_path] = selected_analysis
            rms_settings: dict[str, Any] = {
                "enabled": self.rms_checkbox.isChecked(),
                "real_rms": (
                    self.rms_real_checkbox.isChecked()
                    if self.rms_real_checkbox is not None
                    else True
                ),
                "quantities": [
                    quantity
                    for quantity, check in self.rms_quantity_checks.items()
                    if check.isChecked()
                ],
                "elements": [
                    element
                    for element, check in self.rms_element_checks.items()
                    if check.isChecked()
                ],
            }
            if self.rms_switching_time_mode == rms_analysis.RMS_SWITCHING_TIME_MODE_DISCRETE:
                rms_settings.update(
                    {
                        "switching_time_mode": rms_analysis.RMS_SWITCHING_TIME_MODE_DISCRETE,
                        "switching_times": self._selected_rms_switching_times(),
                        "switching_time_start_s": None,
                        "switching_time_end_s": None,
                    }
                )
            elif self.rms_switching_time_mode == rms_analysis.RMS_SWITCHING_TIME_MODE_RANGE:
                rms_settings.update(
                    {
                        "switching_time_mode": rms_analysis.RMS_SWITCHING_TIME_MODE_RANGE,
                        "switching_times": [],
                        "switching_time_start_s": self._rms_time_edit_value(
                            self.rms_switching_time_start_edit
                        ),
                        "switching_time_end_s": self._rms_time_edit_value(
                            self.rms_switching_time_end_edit
                        ),
                    }
                )
            self.session.rms_settings_by_project[project_path] = rms_settings
        self._save_current_project_exclusions()
        self._update_voltage_selector_state()

    @staticmethod
    def _rms_time_edit_value(edit: QtWidgets.QLineEdit | None) -> float | None:
        if edit is None:
            return None
        try:
            value = float(edit.text().strip())
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    def _selected_rms_switching_times(self) -> list[float]:
        if self.rms_switching_time_list is None:
            return []
        values: list[float] = []
        for row in range(self.rms_switching_time_list.count()):
            item = self.rms_switching_time_list.item(row)
            if item.checkState() != QtCore.Qt.CheckState.Checked:
                continue
            value = item.data(USER_ROLE_RMS_SWITCHING_TIME)
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                values.append(number)
        return sorted(set(values))

    def _update_rms_switching_time_selector_state(self) -> None:
        time_list = self.rms_switching_time_list
        all_check = self.rms_switching_time_all_check
        if time_list is None or all_check is None:
            return
        total_count = time_list.count()
        selected_count = sum(
            time_list.item(row).checkState() == QtCore.Qt.CheckState.Checked
            for row in range(total_count)
        )
        if total_count and selected_count == total_count:
            state = QtCore.Qt.CheckState.Checked
        elif selected_count:
            state = QtCore.Qt.CheckState.PartiallyChecked
        else:
            state = QtCore.Qt.CheckState.Unchecked
        blocker = QtCore.QSignalBlocker(all_check)
        all_check.setCheckState(state)
        all_check.setEnabled(bool(total_count))
        del blocker

    def _on_all_rms_switching_times_changed(self, state: int) -> None:
        if self._loading or self.rms_switching_time_list is None:
            return
        select_all = QtCore.Qt.CheckState(state) in {
            QtCore.Qt.CheckState.Checked,
            QtCore.Qt.CheckState.PartiallyChecked,
        }
        was_loading = self._loading
        self._loading = True
        try:
            item_state = (
                QtCore.Qt.CheckState.Checked
                if select_all
                else QtCore.Qt.CheckState.Unchecked
            )
            for row in range(self.rms_switching_time_list.count()):
                self.rms_switching_time_list.item(row).setCheckState(item_state)
        finally:
            self._loading = was_loading
        self._update_rms_switching_time_selector_state()
        self._on_global_selection_changed()

    def _on_rms_switching_time_selection_requested(
        self,
        row: int,
        additive: bool,
    ) -> None:
        time_list = self.rms_switching_time_list
        if self._loading or time_list is None or not 0 <= row < time_list.count():
            return
        item = time_list.item(row)
        was_selected = item.checkState() == QtCore.Qt.CheckState.Checked
        selected_count = sum(
            time_list.item(index).checkState() == QtCore.Qt.CheckState.Checked
            for index in range(time_list.count())
        )
        was_loading = self._loading
        self._loading = True
        try:
            if additive:
                item.setCheckState(
                    QtCore.Qt.CheckState.Unchecked
                    if was_selected
                    else QtCore.Qt.CheckState.Checked
                )
            else:
                clear_only_selection = was_selected and selected_count == 1
                for index in range(time_list.count()):
                    time_list.item(index).setCheckState(QtCore.Qt.CheckState.Unchecked)
                if not clear_only_selection:
                    item.setCheckState(QtCore.Qt.CheckState.Checked)
        finally:
            self._loading = was_loading
        self._update_rms_switching_time_selector_state()
        self._on_global_selection_changed()

    def _update_voltage_selector_state(self) -> None:
        selected_count = sum(check.isChecked() for check in self.voltage_checks.values())
        total_count = len(self.voltage_checks)
        if self.all_voltages_check is not None:
            if total_count and selected_count == total_count:
                state = QtCore.Qt.CheckState.Checked
            elif selected_count:
                state = QtCore.Qt.CheckState.PartiallyChecked
            else:
                state = QtCore.Qt.CheckState.Unchecked
            blocker = QtCore.QSignalBlocker(self.all_voltages_check)
            self.all_voltages_check.setCheckState(state)
            self.all_voltages_check.setEnabled(bool(total_count))
            del blocker

        if not total_count or not selected_count:
            status = "none"
        elif selected_count == total_count:
            status = "all"
        else:
            status = f"{selected_count}/{total_count}"
        self.voltage_button.setText(f"Voltages ({status})")

    def _on_all_voltages_changed(self, state: int) -> None:
        if self._loading:
            return
        check_state = QtCore.Qt.CheckState(state)
        select_all = check_state in {
            QtCore.Qt.CheckState.Checked,
            QtCore.Qt.CheckState.PartiallyChecked,
        }
        was_loading = self._loading
        self._loading = True
        try:
            for check in self.voltage_checks.values():
                check.setChecked(select_all)
        finally:
            self._loading = was_loading
        self._sync_global_selections_from_ui()
        self.autosave()
        self.update_preview()

    def _on_voltage_selection_requested(
        self,
        selected_check: _CtrlSelectableCheckBox,
        additive: bool,
    ) -> None:
        if self._loading:
            return
        was_loading = self._loading
        self._loading = True
        try:
            if additive:
                selected_check.setChecked(not selected_check.isChecked())
            else:
                selected_count = sum(
                    check.isChecked() for check in self.voltage_checks.values()
                )
                clear_only_selection = selected_check.isChecked() and selected_count == 1
                for check in self.voltage_checks.values():
                    check.setChecked(False)
                if not clear_only_selection:
                    selected_check.setChecked(True)
        finally:
            self._loading = was_loading
        self._on_global_selection_changed()

    def _voltage_sort_key(self, value: str) -> tuple[int, float | str]:
        return (0, float(value)) if is_number(value) else (1, value)

    def _selected_scan(self, project_path: str | None = None) -> scanner.ProjectScan | None:
        if project_path is None:
            project_path = self._current_project_path()
        return self.project_scans.get(project_path) if project_path is not None else None

    def _reload_project_exclusions(self, project_path: str | None = None) -> None:
        if project_path is None:
            project_path = self._current_project_path()
        scan = self._selected_scan(project_path)
        was_loading = self._loading
        self._loading = True
        try:
            if project_path is None:
                self.project_exclusion_label.setText("Select a project.")
            else:
                self.project_exclusion_label.setText(Path(project_path).name)
            self._set_manual_exclusion_rows(
                self.session.manual_exclusions_by_project.get(project_path or "", [])
            )
            self._set_nonconv_proposal_rows(scan.nonconv_cases if scan else [], project_path)
            self._set_high_voltage_proposal_rows(
                scan.high_voltage_exclusions if scan else [],
                project_path,
            )
        finally:
            self._loading = was_loading

    @contextmanager
    def _table_bulk_update(self, table: QtWidgets.QTableWidget):
        blocker = QtCore.QSignalBlocker(table)
        table.setUpdatesEnabled(False)
        try:
            yield
        finally:
            table.setUpdatesEnabled(True)
            del blocker

    def _set_manual_exclusion_rows(self, rows: list[ExclusionRule]) -> None:
        normalized = normalize_exclusion_rules(rows)
        with self._table_bulk_update(self.manual_exclusion_table):
            self.manual_exclusion_table.setRowCount(len(normalized))
            for row, rule in enumerate(normalized):
                self.manual_exclusion_table.setItem(
                    row,
                    0,
                    self._checkbox_item(
                        rule.apply,
                        "Checked rows are excluded from envelope builds.",
                    ),
                )
                for column, value in enumerate(
                    (rule.case, "" if rule.run is None else rule.run, rule.bus),
                    start=1,
                ):
                    self.manual_exclusion_table.setItem(
                        row,
                        column,
                        self._editable_table_item(value),
                    )

    def _checkbox_item(self, checked: bool, tooltip: str) -> QtWidgets.QTableWidgetItem:
        item = QtWidgets.QTableWidgetItem("")
        item.setFlags(
            QtCore.Qt.ItemFlag.ItemIsEnabled
            | QtCore.Qt.ItemFlag.ItemIsSelectable
            | QtCore.Qt.ItemFlag.ItemIsUserCheckable
        )
        item.setCheckState(
            QtCore.Qt.CheckState.Checked if checked else QtCore.Qt.CheckState.Unchecked
        )
        item.setToolTip(tooltip)
        return item

    def _table_item(self, value: object) -> QtWidgets.QTableWidgetItem:
        text = str(value)
        item = QtWidgets.QTableWidgetItem(text)
        item.setToolTip(text)
        item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | QtCore.Qt.ItemFlag.ItemIsSelectable)
        return item

    def _editable_table_item(self, value: object = "") -> QtWidgets.QTableWidgetItem:
        text = str(value)
        item = QtWidgets.QTableWidgetItem(text)
        item.setToolTip(text)
        return item

    def _set_nonconv_proposal_rows(
        self,
        rows: list[scanner.NonConvergentCase],
        project_path: str | None = None,
    ) -> None:
        if project_path is None:
            project_path = self._current_project_path()
        disabled = set(self.session.disabled_nonconv_by_project.get(project_path or "", []))
        prepared_rows = []
        for proposal in rows:
            key = normalize_case_run_exclusions([(proposal.case, proposal.run)])
            prepared_rows.append(
                (
                    not key or key[0] not in disabled,
                    (proposal.case, str(proposal.run), proposal.fault_type, proposal.signal, proposal.reason),
                )
            )
        with self._table_bulk_update(self.nonconv_proposal_table):
            self.nonconv_proposal_table.setRowCount(len(prepared_rows))
            for row, (checked, values) in enumerate(prepared_rows):
                self.nonconv_proposal_table.setItem(
                    row,
                    0,
                    self._checkbox_item(checked, "Checked rows are excluded from envelope builds."),
                )
                for column, value in enumerate(values, start=1):
                    self.nonconv_proposal_table.setItem(row, column, self._table_item(value))
        self._set_nonconv_ui_visible(bool(prepared_rows))

    def _set_high_voltage_proposal_rows(
        self,
        rows: list[scanner.HighVoltageExclusion],
        project_path: str | None = None,
    ) -> None:
        if project_path is None:
            project_path = self._current_project_path()
        if project_path is None or project_path not in self.project_scans:
            with self._table_bulk_update(self.high_voltage_proposal_table):
                self.high_voltage_proposal_table.setRowCount(0)
            self._set_high_voltage_ui_visible(False)
            return
        applied = self._applied_high_voltage_keys(project_path)
        scan_keys = {
            key
            for row in self.project_scans[project_path].high_voltage_exclusions
            for key in normalize_high_voltage_exclusions(
                [(row.voltage, row.case, row.run, row.bus)]
            )
        }
        overrides = set(
            normalize_high_voltage_exclusions(
                self.session.high_voltage_include_overrides_by_project.get(project_path, [])
            )
        )
        overrides.intersection_update(scan_keys)
        if not rows:
            grouped: dict[tuple[str, str, int, str], dict[str, Any]] = {}
            self._high_voltage_groups_by_project.pop(project_path, None)
        else:
            cached_groups = self._high_voltage_groups_by_project.get(project_path)
            if cached_groups is None or cached_groups[0] != id(rows):
                grouped = _group_high_voltage_proposals(rows)
                self._high_voltage_groups_by_project[project_path] = (id(rows), grouped)
            else:
                grouped = cached_groups[1]
        fault_types: dict[tuple[str, int], str] = {}
        needs_fault_types = bool((applied | overrides) - grouped.keys()) or any(
            not values["fault_types"] for values in grouped.values()
        )
        if needs_fault_types:
            fault_types = self._fault_types_by_project.get(project_path)
            if fault_types is None:
                scan = self.project_scans.get(project_path)
                fault_types = scan.fault_types_by_case_run if scan is not None else {}
                self._fault_types_by_project[project_path] = fault_types

        prepared_rows = []
        for key, grouped_values in grouped.items():
            voltage, case, run, bus = key
            prepared_rows.append(
                (
                    key in applied,
                    (
                        voltage,
                        case,
                        str(run),
                        ", ".join(grouped_values["fault_types"])
                        or fault_types.get((case.casefold(), run), ""),
                        bus,
                        grouped_values["max_abs"],
                        grouped_values["limit"],
                        ", ".join(grouped_values["signals"]),
                        _high_voltage_source(grouped_values["sources"]),
                    ),
                )
            )

        for key in sorted(
            (applied | overrides) - grouped.keys(),
            key=lambda item: (item[0], item[1], item[2], item[3]),
        ):
            voltage, case, run, bus = key
            prepared_rows.append(
                (
                    key in applied,
                    (
                        voltage,
                        case,
                        str(run),
                        fault_types.get((case.casefold(), run), ""),
                        bus,
                        "",
                        "",
                        "",
                        scanner.HIGH_VOLTAGE_SOURCE_ANALYSIS,
                    ),
                )
            )

        with self._table_bulk_update(self.high_voltage_proposal_table):
            self.high_voltage_proposal_table.setRowCount(len(prepared_rows))
            for row, (checked, values) in enumerate(prepared_rows):
                self.high_voltage_proposal_table.setItem(
                    row,
                    0,
                    self._checkbox_item(
                        checked,
                        "Checked rows are excluded from envelope builds.",
                    ),
                )
                for column, value in enumerate(values, start=1):
                    self.high_voltage_proposal_table.setItem(row, column, self._table_item(value))
        self._set_high_voltage_ui_visible(bool(rows or applied or overrides))

    def _clear_project_ui_caches(self, project_paths: Iterable[str] | None = None) -> None:
        if project_paths is None:
            self._cancel_rms_catalog_workers()
            self._fault_types_by_project.clear()
            self._high_voltage_groups_by_project.clear()
            self._mm_catalog_context_by_project.clear()
            self._rms_selector_values_by_project.clear()
            self._preview_cache.clear()
            return
        normalized_paths = {str(Path(path).resolve()) for path in project_paths}
        self._cancel_rms_catalog_workers(normalized_paths)
        for normalized in normalized_paths:
            self._fault_types_by_project.pop(normalized, None)
            self._high_voltage_groups_by_project.pop(normalized, None)
            self._mm_catalog_context_by_project.pop(normalized, None)
            self._rms_selector_values_by_project.pop(normalized, None)
        self._preview_cache = {
            key: value
            for key, value in self._preview_cache.items()
            if key[0] not in normalized_paths
        }

    def _set_high_voltage_ui_visible(self, visible: bool) -> None:
        index = self.exclusion_tabs.indexOf(self.high_voltage_tab)
        if visible and index < 0:
            self.exclusion_tabs.addTab(self.high_voltage_tab, "High Voltage")
        elif not visible and index >= 0:
            self.exclusion_tabs.removeTab(index)

    def _set_nonconv_ui_visible(self, visible: bool) -> None:
        index = self.exclusion_tabs.indexOf(self.nonconv_tab)
        if visible and index < 0:
            high_voltage_index = self.exclusion_tabs.indexOf(self.high_voltage_tab)
            if high_voltage_index >= 0:
                self.exclusion_tabs.insertTab(high_voltage_index, self.nonconv_tab, "NonConv")
            else:
                self.exclusion_tabs.addTab(self.nonconv_tab, "NonConv")
        elif not visible and index >= 0:
            self.exclusion_tabs.removeTab(index)

    def _append_manual_exclusion_row(self, rule: ExclusionRule | None = None) -> int:
        rule = rule or ExclusionRule()
        row = self.manual_exclusion_table.rowCount()
        self.manual_exclusion_table.insertRow(row)
        self.manual_exclusion_table.setItem(
            row,
            0,
            self._checkbox_item(
                rule.apply,
                "Checked rows are excluded from envelope builds.",
            ),
        )
        for column, value in enumerate(
            (rule.case, "" if rule.run is None else rule.run, rule.bus),
            start=1,
        ):
            self.manual_exclusion_table.setItem(
                row,
                column,
                self._editable_table_item(value),
            )
        return row

    def _enable_table_clipboard(
        self,
        table: QtWidgets.QTableWidget,
        *,
        paste: bool = False,
    ) -> None:
        shortcut = QtGui.QShortcut(QtGui.QKeySequence.StandardKey.Copy, table)
        shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(lambda checked=False, target=table: self._copy_table_selection(target))
        self._table_shortcuts.append(shortcut)
        if paste:
            paste_shortcut = QtGui.QShortcut(QtGui.QKeySequence.StandardKey.Paste, table)
            paste_shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
            paste_shortcut.activated.connect(self._paste_manual_exclusions)
            self._table_shortcuts.append(paste_shortcut)

    def _table_clipboard_value(self, table: QtWidgets.QTableWidget, row: int, column: int) -> str:
        item = table.item(row, column)
        if item is None:
            return ""
        if item.flags() & QtCore.Qt.ItemFlag.ItemIsUserCheckable and not item.text():
            return "Yes" if item.checkState() == QtCore.Qt.CheckState.Checked else "No"
        return item.text()

    def _copy_table_selection(self, table: QtWidgets.QTableWidget) -> None:
        indexes = table.selectedIndexes()
        if not indexes:
            return
        rows = sorted({index.row() for index in indexes})
        columns = sorted({index.column() for index in indexes})
        lines: list[str] = []
        if len(rows) == table.rowCount() and len(columns) == table.columnCount():
            lines.append(
                "\t".join(
                    table.horizontalHeaderItem(column).text()
                    if table.horizontalHeaderItem(column) is not None
                    else ""
                    for column in columns
                )
            )
        for row in rows:
            lines.append(
                "\t".join(self._table_clipboard_value(table, row, column) for column in columns)
            )
        QtWidgets.QApplication.clipboard().setText("\n".join(lines))

    def _selected_rows(self, table: QtWidgets.QTableWidget) -> list[int]:
        return sorted({index.row() for index in table.selectedIndexes()}, reverse=True)

    def _manual_exclusion_rows(self) -> list[ExclusionRule]:
        rows: list[dict[str, object]] = []
        for row in range(self.manual_exclusion_table.rowCount()):
            apply_item = self.manual_exclusion_table.item(row, 0)
            values = [
                self.manual_exclusion_table.item(row, column).text()
                if self.manual_exclusion_table.item(row, column) is not None
                else ""
                for column in range(1, 4)
            ]
            rows.append(
                {
                    "apply": (
                        apply_item is not None
                        and apply_item.checkState() == QtCore.Qt.CheckState.Checked
                    ),
                    "case": values[0],
                    "run": values[1],
                    "bus": values[2],
                }
            )
        return normalize_exclusion_rules(rows)

    def _paste_manual_exclusions(self) -> None:
        lines = [
            line.split("\t")
            for line in QtWidgets.QApplication.clipboard().text().splitlines()
            if line.strip()
        ]
        if not lines:
            return

        header_names = {"apply", "case", "run", "bus"}
        first = [value.strip().casefold() for value in lines[0]]
        has_header = (
            all(value in header_names for value in first)
            and (len(first) > 1 or first == ["apply"])
        )
        if has_header:
            column_map = {
                source: ("apply", "case", "run", "bus").index(name)
                for source, name in enumerate(first)
            }
            data_rows = lines[1:]
        else:
            current_column = self.manual_exclusion_table.currentColumn()
            if current_column < 0:
                current_column = 0 if len(first) >= 4 else 1
            column_map = {
                source: current_column + source
                for source in range(len(first))
                if current_column + source < self.manual_exclusion_table.columnCount()
            }
            data_rows = lines
        if not data_rows:
            return

        start_row = self.manual_exclusion_table.currentRow()
        if start_row < 0:
            start_row = self.manual_exclusion_table.rowCount()
        with self._table_bulk_update(self.manual_exclusion_table):
            for offset, values in enumerate(data_rows):
                target_row = start_row + offset
                while target_row >= self.manual_exclusion_table.rowCount():
                    self._append_manual_exclusion_row()
                for source_column, value in enumerate(values):
                    target_column = column_map.get(source_column)
                    if target_column is None:
                        continue
                    if target_column == 0:
                        checked = value.strip().casefold() not in {
                            "0",
                            "false",
                            "no",
                            "off",
                            "unchecked",
                            "none",
                        }
                        item = self.manual_exclusion_table.item(target_row, 0)
                        if item is not None:
                            item.setCheckState(
                                QtCore.Qt.CheckState.Checked
                                if checked
                                else QtCore.Qt.CheckState.Unchecked
                            )
                    else:
                        item = self.manual_exclusion_table.item(target_row, target_column)
                        if item is None:
                            item = self._editable_table_item()
                            self.manual_exclusion_table.setItem(target_row, target_column, item)
                        item.setText(value.strip())
                        item.setToolTip(value.strip())
        self._on_project_exclusions_changed()

    def _disabled_nonconv_rows(self) -> list[tuple[str, int]]:
        rows: list[tuple[str, int]] = []
        for row in range(self.nonconv_proposal_table.rowCount()):
            apply_item = self.nonconv_proposal_table.item(row, 0)
            if apply_item is None or apply_item.checkState() == QtCore.Qt.CheckState.Checked:
                continue
            case_item = self.nonconv_proposal_table.item(row, 1)
            run_item = self.nonconv_proposal_table.item(row, 2)
            if case_item is not None and run_item is not None:
                rows.append((case_item.text(), run_item.text()))
        return normalize_case_run_exclusions(rows)

    def _high_voltage_table_key(
        self,
        row: int,
    ) -> tuple[str, str, int, str] | None:
        values = [
            self.high_voltage_proposal_table.item(row, column).text()
            if self.high_voltage_proposal_table.item(row, column) is not None
            else ""
            for column in (1, 2, 3, 5)
        ]
        normalized = normalize_high_voltage_exclusions(
            [(values[0], values[1], values[2], values[3])]
        )
        return normalized[0] if normalized else None

    def _applied_high_voltage_keys(
        self,
        project_path: str,
    ) -> set[tuple[str, str, int, str]]:
        scan = self.project_scans.get(project_path)
        if scan is None:
            return set()
        scan_keys = {
            key
            for row in scan.high_voltage_exclusions
            for key in normalize_high_voltage_exclusions(
                [(row.voltage, row.case, row.run, row.bus)]
            )
        }
        applied = {
            key
            for row in scan.high_voltage_exclusions
            if row.excluded or _is_pscad_log_high_voltage_row(row)
            for key in normalize_high_voltage_exclusions(
                [(row.voltage, row.case, row.run, row.bus)]
            )
        }
        overrides = set(
            normalize_high_voltage_exclusions(
                self.session.high_voltage_include_overrides_by_project.get(project_path, [])
            )
        )
        overrides.intersection_update(scan_keys)
        return applied - overrides

    def _high_voltage_proposals_by_project(
        self,
        project_paths: Iterable[str],
    ) -> dict[str, list[dict[str, object]]]:
        result: dict[str, list[dict[str, object]]] = {}
        for project_path in project_paths:
            scan = self.project_scans.get(project_path)
            if scan is None:
                continue
            grouped = _group_high_voltage_proposals(scan.high_voltage_exclusions)
            applied = self._applied_high_voltage_keys(project_path)
            records: list[dict[str, object]] = []
            for (voltage, case, run, bus), values in grouped.items():
                records.append(
                    {
                        "Voltage": voltage,
                        "Case": case,
                        "Run": run,
                        "Fault_type": ", ".join(values["fault_types"]),
                        "MM_name": bus,
                        "Measurement": ", ".join(values["measurements"]),
                        "Signal": ", ".join(values["signals"]),
                        "File": ", ".join(values["files"]),
                        "Excluded_values": ", ".join(values["excluded_values"]),
                        "Max_abs": values["max_abs"],
                        "Limit": values["limit"],
                        "Source": _high_voltage_source(values["sources"]),
                        "Applied": (voltage, case, run, bus) in applied,
                    }
                )
            if records:
                result[project_path] = records
        return result

    def _set_high_voltage_include_overrides(
        self,
        project_path: str,
        overrides: Iterable[tuple[str, str, int, str]],
    ) -> None:
        normalized = normalize_high_voltage_exclusions(list(overrides))
        if normalized:
            self.session.high_voltage_include_overrides_by_project[project_path] = normalized
        else:
            self.session.high_voltage_include_overrides_by_project.pop(project_path, None)

    def _save_current_project_exclusions(self) -> None:
        project_path = self._current_project_path()
        if project_path is None:
            return
        manual_exclusions = self._manual_exclusion_rows()
        if manual_exclusions:
            self.session.manual_exclusions_by_project[project_path] = manual_exclusions
        else:
            self.session.manual_exclusions_by_project.pop(project_path, None)

        disabled_nonconv = self._disabled_nonconv_rows()
        if disabled_nonconv:
            self.session.disabled_nonconv_by_project[project_path] = disabled_nonconv
        else:
            self.session.disabled_nonconv_by_project.pop(project_path, None)

    def _on_project_exclusions_changed(self) -> None:
        if self._loading:
            return
        self._save_current_project_exclusions()
        project_path = self._current_project_path()
        if project_path is not None:
            sustained_sdpf.invalidate_results(project_path)
        self.autosave()

    def _on_manual_exclusion_table_changed(
        self,
        _item: QtWidgets.QTableWidgetItem,
    ) -> None:
        self._on_project_exclusions_changed()

    def _on_nonconv_table_changed(self, item: QtWidgets.QTableWidgetItem) -> None:
        if item.column() == 0:
            self._on_project_exclusions_changed()

    def _on_high_voltage_table_changed(self, item: QtWidgets.QTableWidgetItem) -> None:
        if item.column() != 0 or self._loading:
            return
        project_path = self._current_project_path()
        key = self._high_voltage_table_key(item.row())
        if project_path is not None and key is not None:
            overrides = set(
                normalize_high_voltage_exclusions(
                    self.session.high_voltage_include_overrides_by_project.get(project_path, [])
                )
            )
            if item.checkState() == QtCore.Qt.CheckState.Checked:
                overrides.discard(key)
            elif key in self._applied_high_voltage_keys(project_path):
                overrides.add(key)
            self._set_high_voltage_include_overrides(project_path, overrides)
        self._on_project_exclusions_changed()

    def _set_all_exclusion_rows_checked(
        self,
        table: QtWidgets.QTableWidget,
        checked: bool,
    ) -> None:
        project_path = self._current_project_path()
        applied_before = (
            self._applied_high_voltage_keys(project_path)
            if table is self.high_voltage_proposal_table and project_path is not None
            else set()
        )
        visible_keys = {
            key
            for row in range(table.rowCount())
            if table is self.high_voltage_proposal_table
            and (key := self._high_voltage_table_key(row)) is not None
        }
        was_loading = self._loading
        self._loading = True
        try:
            with self._table_bulk_update(table):
                for row in range(table.rowCount()):
                    item = table.item(row, 0)
                    if item is not None:
                        item.setCheckState(
                            QtCore.Qt.CheckState.Checked
                            if checked
                            else QtCore.Qt.CheckState.Unchecked
                        )
        finally:
            self._loading = was_loading
        if table is self.high_voltage_proposal_table and project_path is not None:
            overrides = set(
                normalize_high_voltage_exclusions(
                    self.session.high_voltage_include_overrides_by_project.get(project_path, [])
                )
            )
            if checked:
                overrides.difference_update(visible_keys)
            else:
                overrides.update(applied_before & visible_keys)
            self._set_high_voltage_include_overrides(project_path, overrides)
        self._on_project_exclusions_changed()

    def _add_manual_exclusion_row(self) -> None:
        with self._table_bulk_update(self.manual_exclusion_table):
            row = self._append_manual_exclusion_row()
        self.manual_exclusion_table.setCurrentCell(row, 1)
        self.manual_exclusion_table.editItem(self.manual_exclusion_table.item(row, 1))
        self._on_project_exclusions_changed()

    def _delete_manual_exclusion_rows(self) -> None:
        for row in self._selected_rows(self.manual_exclusion_table):
            self.manual_exclusion_table.removeRow(row)
        self._on_project_exclusions_changed()

    def _on_global_selection_changed(self) -> None:
        if self._loading:
            return
        self._sync_global_selections_from_ui()
        self.autosave()
        self.update_preview()

    def _on_project_item_changed(self, item: QtWidgets.QTreeWidgetItem, column: int) -> None:
        if self._loading or column != 0:
            return
        path = item.data(0, USER_ROLE_PATH)
        for project in self.session.projects:
            if project.path == path:
                project.selected = item.checkState(0) == QtCore.Qt.CheckState.Checked
                break
        self._update_voltage_options_from_scans()
        self._update_rms_selector_state()
        self.autosave()
        self.update_preview()

    def _on_project_selection_changed(
        self,
        current: QtWidgets.QTreeWidgetItem | None,
        _previous: QtWidgets.QTreeWidgetItem | None,
    ) -> None:
        if self._loading:
            return
        project_path = self._project_path_from_item(current)
        self._update_project_header()
        self._update_project_selection_visual(current, _previous)
        if current is None:
            self._load_dashboard_figure_list(None)
            self._reload_project_exclusions(None)
            self._load_project_analysis_options(None, load_catalog=False)
            return
        self._load_dashboard_figure_list(project_path)
        self._reload_project_exclusions(project_path)
        self._load_project_analysis_options(project_path, load_catalog=False)
        self.update_preview()

    def _update_project_selection_visual(
        self,
        current: QtWidgets.QTreeWidgetItem | None,
        previous: QtWidgets.QTreeWidgetItem | None = None,
    ) -> None:
        """Keep the active project obvious even when the tree loses focus."""
        # Font changes emit ``itemChanged`` just like edits to the check state.
        # Block the tree signal while applying this presentation-only update so
        # selecting a project does not rerun the project-settings path.
        blocker = QtCore.QSignalBlocker(self.project_tree)
        try:
            items: list[QtWidgets.QTreeWidgetItem] = []
            for item in (previous, current):
                if item is not None and not any(item is other for other in items):
                    items.append(item)
            for item in items:
                try:
                    font = item.font(0)
                except RuntimeError:
                    # A tree rebuild can delete the previous C++ item before
                    # Qt delivers the selection-change notification.
                    continue
                is_current = item is current
                if font.bold() != is_current:
                    font.setBold(is_current)
                    item.setFont(0, font)
        finally:
            del blocker

    def _handle_project_tree_double_click(
        self,
        item: QtWidgets.QTreeWidgetItem | None,
        column: int,
    ) -> None:
        if item is None:
            return
        if self.project_tree.currentItem() is not item:
            self.project_tree.setCurrentItem(item)
        if column == 0:
            self.open_settings_dialog()
        elif column == 1:
            project_path = item.data(0, USER_ROLE_PATH)
            if project_path:
                QtGui.QDesktopServices.openUrl(
                    QtCore.QUrl.fromLocalFile(str(project_path))
                )

    def _on_scope_item_changed(self, item: QtWidgets.QListWidgetItem) -> None:
        if self._loading:
            return
        folder = item.data(USER_ROLE_SCOPE_FOLDER)
        for scope in self.session.scopes:
            if scope.folder == folder:
                scope.selected = item.checkState() == QtCore.Qt.CheckState.Checked
                break
        self.autosave()
        self.update_preview()

    def _on_dashboard_figure_item_changed(self, item: QtWidgets.QListWidgetItem) -> None:
        if self._loading:
            return
        project_path = self._current_project_path()
        if project_path is None and not self.session.dashboard_figure_apply_to_all:
            return
        checked = self._checked_dashboard_figure_ids()
        if self.session.dashboard_figure_apply_to_all:
            self.session.dashboard_figure_shared_selection = checked
            self.session.dashboard_figure_shared_selection_initialized = True
        else:
            self.session.dashboard_figure_selection_by_project[project_path] = checked
        self._update_dashboard_figure_mode_indicator()
        self.autosave()

    def _on_dashboard_figure_apply_all_changed(self, checked: bool) -> None:
        if self._loading:
            return
        current_path = self._current_project_path()
        if checked:
            if self.dashboard_figure_list.count():
                self.session.dashboard_figure_shared_selection = (
                    self._checked_dashboard_figure_ids()
                )
                self.session.dashboard_figure_shared_selection_initialized = True
            else:
                self._ensure_shared_dashboard_selection()
        else:
            self._ensure_shared_dashboard_selection()
            shared_selection = (
                self.session.dashboard_figure_shared_selection
                if self.session.dashboard_figure_shared_selection_initialized
                else []
            )
            for project in self.session.projects:
                if project.path in self.session.dashboard_figure_selection_by_project:
                    continue
                available_ids = {
                    figure.id for figure in self.dashboard_figures.get(project.path, [])
                }
                if available_ids:
                    self.session.dashboard_figure_selection_by_project[project.path] = [
                        figure_id
                        for figure_id in shared_selection
                        if figure_id in available_ids
                    ]
                else:
                    self.session.dashboard_figure_selection_by_project.pop(
                        project.path,
                        None,
                    )
        self.session.dashboard_figure_apply_to_all = checked
        self._update_dashboard_figure_header()
        self._load_dashboard_figure_list(current_path)
        self._update_dashboard_figure_mode_indicator()
        self.autosave()

    def _current_project_path(self) -> str | None:
        return self._project_path_from_item(self.project_tree.currentItem())

    def _project_path_from_item(
        self,
        item: QtWidgets.QTreeWidgetItem | None,
    ) -> str | None:
        if item is None:
            return None
        value = item.data(0, USER_ROLE_PATH)
        return str(value) if value else None

    def _dashboard_figure_catalog(self) -> list[DashboardFigure]:
        catalog: dict[str, DashboardFigure] = {}
        for project in self.session.projects:
            for figure in self.dashboard_figures.get(project.path, []):
                catalog.setdefault(figure.id, figure)
        return list(catalog.values())

    def _ensure_shared_dashboard_selection(self) -> None:
        if self.session.dashboard_figure_shared_selection_initialized:
            return
        figures = self._dashboard_figure_catalog()
        if figures:
            self.session.dashboard_figure_shared_selection = [
                figure.id for figure in figures
            ]
            self.session.dashboard_figure_shared_selection_initialized = True

    def _update_dashboard_figure_header(self) -> None:
        project_path = self._current_project_path()
        if project_path:
            project_name = Path(project_path).name or project_path
            self.dashboard_figure_header.setText(f"Dashboard Figures: {project_name}")
        else:
            self.dashboard_figure_header.setText("Dashboard Figures")

    def _dashboard_local_selections_are_mixed(self) -> bool:
        selected_projects = [
            project
            for project in self.session.projects
            if project.selected
        ]
        selections: list[tuple[str, ...]] = []
        for project in selected_projects:
            available_ids = {
                figure.id for figure in self.dashboard_figures.get(project.path, [])
            }
            selection = self.session.dashboard_figure_selection_by_project.get(project.path)
            if selection is None:
                selection = (
                    self.session.dashboard_figure_shared_selection
                    if self.session.dashboard_figure_shared_selection_initialized
                    else list(available_ids)
                )
            selections.append(
                tuple(figure_id for figure_id in selection if figure_id in available_ids)
            )
        return bool(selections) and any(selection != selections[0] for selection in selections[1:])

    def _update_dashboard_figure_mode_indicator(self) -> None:
        if self.session.dashboard_figure_apply_to_all:
            text = "[x] Shared"
            tooltip = "One saved figure selection is used for every checked project."
        elif self._dashboard_local_selections_are_mixed():
            text = "[-] Mixed"
            tooltip = "Checked projects have different project-specific figure selections."
        else:
            project_path = self._current_project_path()
            project_name = Path(project_path).name if project_path else "project"
            text = f"[ ] Local: {project_name}"
            tooltip = "The active project's figure selection is used for its report."
        self.dashboard_figure_mode_indicator.setText(text)
        self.dashboard_figure_mode_indicator.setToolTip(tooltip)

    def _dashboard_figure_ids_for_project(self, project_path: str) -> list[str]:
        figures = self.dashboard_figures.get(project_path, [])
        available_ids = {figure.id for figure in figures}
        if self.session.dashboard_figure_apply_to_all:
            self._ensure_shared_dashboard_selection()
            selection = (
                self.session.dashboard_figure_shared_selection
                if self.session.dashboard_figure_shared_selection_initialized
                else [figure.id for figure in figures]
            )
        else:
            selection = self.session.dashboard_figure_selection_by_project.get(project_path)
            if selection is None:
                selection = (
                    self.session.dashboard_figure_shared_selection
                    if self.session.dashboard_figure_shared_selection_initialized
                    else [figure.id for figure in figures]
                )
        return [figure_id for figure_id in selection if figure_id in available_ids]

    def _checked_dashboard_figure_ids(self) -> list[str]:
        checked: list[str] = []
        for row in range(self.dashboard_figure_list.count()):
            item = self.dashboard_figure_list.item(row)
            if item.checkState() == QtCore.Qt.CheckState.Checked:
                checked.append(str(item.data(USER_ROLE_FIGURE_ID)))
        return checked

    def _load_dashboard_figure_list(self, project_path: str | None) -> None:
        was_loading = self._loading
        self._loading = True
        try:
            self.dashboard_figure_list.setUpdatesEnabled(False)
            blocker = QtCore.QSignalBlocker(self.dashboard_figure_list)
            try:
                self.dashboard_figure_list.clear()
                if self.session.dashboard_figure_apply_to_all:
                    self._ensure_shared_dashboard_selection()
                    figures = self._dashboard_figure_catalog()
                    selected_ids = set(
                        self.session.dashboard_figure_shared_selection
                        if self.session.dashboard_figure_shared_selection_initialized
                        else (figure.id for figure in figures)
                    )
                else:
                    figures = self.dashboard_figures.get(project_path, []) if project_path else []
                    selected_ids = (
                        set(self._dashboard_figure_ids_for_project(project_path))
                        if project_path
                        else set()
                    )
                for figure in figures:
                    item = QtWidgets.QListWidgetItem(figure.label, self.dashboard_figure_list)
                    item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
                    item.setData(USER_ROLE_FIGURE_ID, figure.id)
                    available_projects = sum(
                        figure.id in {
                            available.id
                            for available in self.dashboard_figures.get(project.path, [])
                        }
                        for project in self.session.projects
                        if project.selected
                    )
                    total_projects = sum(
                        project.selected for project in self.session.projects
                    )
                    tooltip = figure.label
                    if self.session.dashboard_figure_apply_to_all and total_projects:
                        tooltip = (
                            f"{figure.label}\nAvailable in {available_projects}/"
                            f"{total_projects} checked projects."
                        )
                    item.setToolTip(tooltip)
                    item.setCheckState(
                        QtCore.Qt.CheckState.Checked
                        if figure.id in selected_ids
                        else QtCore.Qt.CheckState.Unchecked
                    )
            finally:
                del blocker
                self.dashboard_figure_list.setUpdatesEnabled(True)
            self._update_dashboard_figure_header()
            self._update_dashboard_figure_mode_indicator()
        finally:
            self._loading = was_loading

    def add_project(self) -> None:
        selected_paths = [
            str(Path(path).resolve())
            for path in _select_project_directories(self, Path.cwd())
        ]
        existing_paths = {
            project.path.casefold()
            for project in self.session.projects
        }
        project_paths = []
        for path in selected_paths:
            path_key = path.casefold()
            if path_key in existing_paths:
                continue
            existing_paths.add(path_key)
            project_paths.append(path)
        if not project_paths:
            return
        for project_path in project_paths:
            self.session.add_project(project_path)
        self._loading = True
        try:
            self._reload_project_tree()
        finally:
            self._loading = False
        self.autosave()
        self._select_project_path(project_paths[0])
        self._reload_project_exclusions()
        self.refresh_project_scans(project_paths=project_paths)

    def delete_selected_projects(self) -> None:
        selected_items = self.project_tree.selectedItems()
        if not selected_items:
            return
        paths = {str(item.data(0, USER_ROLE_PATH)) for item in selected_items}
        self._clear_project_ui_caches(paths)
        self.session.remove_projects(paths)
        for path in paths:
            self.project_scans.pop(path, None)
            self.dashboard_figures.pop(path, None)
            self._mm_catalog_context_by_project.pop(str(Path(path).resolve()), None)
        try:
            project_scan_cache.remove_projects(paths)
        except OSError as exc:
            self.log(f"Project scan cache cleanup failed: {exc}")
        self._loading = True
        try:
            self._reload_project_tree()
        finally:
            self._loading = False
        self._reload_project_exclusions()
        self.autosave()
        self.update_preview()

    def _set_all_projects(self, selected: bool) -> None:
        self._loading = True
        try:
            for project in self.session.projects:
                project.selected = selected
            self._reload_project_tree()
        finally:
            self._loading = False
        self._load_dashboard_figure_list(self._current_project_path())
        self._reload_project_exclusions()
        self.autosave()
        self.update_preview()

    def add_scope(self, mode: str) -> None:
        try:
            self.session.add_scope(mode, self.scope_tokens_edit.text())
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Scope", str(exc))
            return
        self.scope_tokens_edit.clear()
        self._loading = True
        try:
            self._reload_scope_list()
        finally:
            self._loading = False
        self.autosave()
        self.update_preview()

    def rename_selected_scope(self, item: QtWidgets.QListWidgetItem | None = None) -> None:
        if item is None:
            item = self.scope_list.currentItem()
        if item is None:
            return
        folder = item.data(USER_ROLE_SCOPE_FOLDER)
        scope = self._scope_by_folder(str(folder))
        if scope is None:
            return
        name, ok = QtWidgets.QInputDialog.getText(
            self,
            "Rename Scope",
            "Scope display name:",
            text=scope.name,
        )
        if not ok or not name.strip():
            return
        scope.name = name.strip()
        self._loading = True
        try:
            self._reload_scope_list()
        finally:
            self._loading = False
        self.autosave()
        self.update_preview()

    def delete_selected_scope(self) -> None:
        item = self.scope_list.currentItem()
        if item is None:
            return
        folder = str(item.data(USER_ROLE_SCOPE_FOLDER))
        scope = self._scope_by_folder(folder)
        if scope is None or scope.mode == "full":
            return
        self.session.scopes = [value for value in self.session.scopes if value.folder != folder]
        self._loading = True
        try:
            self._reload_scope_list()
        finally:
            self._loading = False
        self.autosave()
        self.update_preview()

    def _scope_by_folder(self, folder: str) -> ScopeEntry | None:
        for scope in self.session.scopes:
            if scope.folder == folder:
                return scope
        return None

    def save_session_as(self) -> None:
        storage.SESSION_DIR.mkdir(parents=True, exist_ok=True)
        path_text, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Save Analysis Session",
            str(storage.SESSION_DIR / "analysis.analysis_session.json"),
            "Analysis sessions (*.analysis_session.json);;JSON (*.json)",
        )
        if not path_text:
            return
        storage.save_session(Path(path_text), self.session)
        self.log(f"Saved session: {path_text}")

    def load_session_from_file(self) -> None:
        path_text, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Load Analysis Session",
            str(storage.SESSION_DIR),
            "Analysis sessions (*.analysis_session.json);;JSON (*.json)",
        )
        if not path_text:
            return
        try:
            loaded_session = storage.load_session(Path(path_text))
        except (OSError, UnicodeDecodeError, TypeError, ValueError) as exc:
            self.log(f"Session could not be loaded: {path_text} | {exc}")
            QtWidgets.QMessageBox.warning(
                self,
                "Load Session",
                f"The selected session is invalid or unreadable.\n\n{exc}",
            )
            return
        self.session = loaded_session
        self.session.ensure_full_scope()
        self._load_session_to_ui()
        self.autosave()
        self.refresh_project_scans()
        self.log(f"Loaded session: {path_text}")

    def clear_session(self) -> None:
        answer = QtWidgets.QMessageBox.question(
            self,
            "Clear Session",
            "Clear projects, scopes, selected voltages/events, dashboard figure choices, and autosave?",
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.session = AppSession.default()
        self.project_scans.clear()
        self.dashboard_figures.clear()
        self._mm_catalog_context_by_project.clear()
        self._autosave_timer.stop()
        storage.clear_autosave()
        try:
            project_scan_cache.clear()
        except OSError as exc:
            self.log(f"Project scan cache cleanup failed: {exc}")
        self._load_session_to_ui()
        self._load_dashboard_figure_list(None)
        self.update_preview()
        self.set_status("Session cleared")
        self.log("Session cleared. Autosave was removed.")

    def autosave(self) -> None:
        self._autosave_timer.start()

    def _save_autosave_now(self) -> None:
        storage.save_autosave(self.session)

    def selected_project_paths(self) -> list[str]:
        return [project.path for project in self.session.projects if project.selected]

    def selected_scopes(self) -> list[ScopeEntry]:
        return [scope for scope in self.session.scopes if scope.selected]

    def _selected_work(self, action: str) -> tuple[list[str], list[ScopeEntry]] | None:
        projects = self.selected_project_paths()
        scopes = self.selected_scopes()
        if not projects or not scopes:
            self.log(f"{action} skipped: select at least one project and one scope.")
            return None
        return projects, scopes

    def _start_selected_action(
        self,
        action: str,
        title: str,
        work_factory,
        on_success_factory=None,
    ) -> None:
        """Run a selected-project action without repeating its task plumbing."""
        selected = self._selected_work(action)
        if selected is None:
            return
        projects, scopes = selected

        def work(log, cancel, progress):
            return work_factory(projects, scopes, log, cancel, progress)

        on_success = (
            on_success_factory(projects)
            if on_success_factory is not None
            else None
        )
        self._start_background_task(title, work, on_success)

    def _ensure_voltage_um(self, projects: list[str], voltages: list[str]) -> bool:
        for project_path in projects:
            overrides = self.session.voltage_um_overrides_by_project.get(project_path, {})

            def available_voltage_keys() -> set[str]:
                scan = self.project_scans.get(project_path)
                configs = (
                    scan.voltage_configs
                    if scan is not None
                    else load_voltage_configs(project_path, um_overrides={})
                )
                migrated_overrides = normalize_voltage_um_overrides(overrides, configs)
                return set(configs) | set(migrated_overrides)

            try:
                available = available_voltage_keys()
            except ValueError as exc:
                QtWidgets.QMessageBox.warning(
                    self,
                    "Conflicting Um overrides",
                    f"{Path(project_path).name}: {exc}\n\n"
                    "Open Settings > Voltage Um and clear one of the conflicting values.",
                )
                return False
            missing = [voltage for voltage in voltages if voltage not in available]
            if not missing:
                continue
            self._select_project_path(project_path)
            message = QtWidgets.QMessageBox(self)
            message.setIcon(QtWidgets.QMessageBox.Icon.Warning)
            message.setWindowTitle("Missing Um")
            message.setText(
                f"{Path(project_path).name}: Um is missing for {', '.join(missing)} kV."
            )
            message.setInformativeText("Open Settings and enter Um on the Voltage Um tab before building envelopes.")
            settings_button = message.addButton("Open Settings", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            message.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
            message.exec()
            if message.clickedButton() is not settings_button:
                return False
            self.open_settings_dialog("Voltage Um")
            overrides = self.session.voltage_um_overrides_by_project.get(project_path, {})
            try:
                available = available_voltage_keys()
            except ValueError as exc:
                QtWidgets.QMessageBox.warning(
                    self,
                    "Conflicting Um overrides",
                    f"{Path(project_path).name}: {exc}\n\n"
                    "Clear one of the conflicting values in Settings > Voltage Um.",
                )
                return False
            still_missing = [voltage for voltage in voltages if voltage not in available]
            if still_missing:
                QtWidgets.QMessageBox.warning(
                    self,
                    "Missing Um",
                    f"Envelope build skipped. Um is still missing for {', '.join(still_missing)} kV.",
                )
                return False
        return True

    def _effective_exclusions_by_project(self) -> dict[str, list[ExclusionRule]]:
        result = {
            project: [rule for rule in normalize_exclusion_rules(exclusions) if rule.apply]
            for project, exclusions in self.session.manual_exclusions_by_project.items()
        }
        for project_path, scan in self.project_scans.items():
            disabled = set(self.session.disabled_nonconv_by_project.get(project_path, []))
            detected = [
                ExclusionRule(case=row.case, run=row.run)
                for row in scan.nonconv_cases
                if (row.case, row.run) not in disabled
            ]
            result.setdefault(project_path, []).extend(detected)
        high_voltage_projects = set(self.project_scans)
        for project_path in high_voltage_projects:
            scan = self.project_scans[project_path]
            log_keys = {
                key
                for row in scan.high_voltage_exclusions
                if _is_pscad_log_high_voltage_row(row)
                for key in normalize_high_voltage_exclusions(
                    [(row.voltage, row.case, row.run, row.bus)]
                )
            }
            result.setdefault(project_path, []).extend(
                ExclusionRule(voltage=voltage, case=case, run=run, bus=bus)
                for voltage, case, run, bus in self._applied_high_voltage_keys(project_path)
                if (voltage, case, run, bus) not in log_keys
            )
        for project_path in list(result):
            normalized = normalize_exclusion_rules(result[project_path])
            if normalized:
                result[project_path] = normalized
            else:
                result.pop(project_path)
        return result

    def _reconcile_project_high_voltage_overrides(
        self,
        project_paths: Iterable[str],
    ) -> None:
        """Discard include overrides that are absent from the current scan."""
        for project_path in project_paths:
            normalized_path = str(Path(project_path).resolve())
            scan = self.project_scans.get(normalized_path)
            current_keys = (
                set(
                    normalize_high_voltage_exclusions(
                        [
                            (row.voltage, row.case, row.run, row.bus)
                            for row in scan.high_voltage_exclusions
                        ]
                    )
                )
                if scan is not None
                else set()
            )
            overrides = normalize_high_voltage_exclusions(
                self.session.high_voltage_include_overrides_by_project.get(
                    normalized_path,
                    [],
                )
            )
            if scan is not None:
                overrides = [
                    (
                        canonical_voltage_key(voltage, scan.voltage_configs),
                        case,
                        run,
                        bus,
                    )
                    for voltage, case, run, bus in overrides
                ]
            retained = list(dict.fromkeys(key for key in overrides if key in current_keys))
            if retained:
                self.session.high_voltage_include_overrides_by_project[normalized_path] = retained
            else:
                self.session.high_voltage_include_overrides_by_project.pop(normalized_path, None)

    def refresh_project_scans(
        self,
        project_paths: Iterable[str] | None = None,
        *,
        force: bool = False,
    ) -> None:
        if self._busy:
            return
        current_path = self._current_project_path()
        paths = list(
            dict.fromkeys(
                str(Path(path).resolve())
                for path in (
                    project_paths
                    if project_paths is not None
                    else [project.path for project in self.session.projects]
                )
            )
        )
        if not paths:
            self.project_scans.clear()
            self._clear_project_ui_caches()
            self.session.status_cache.clear()
            try:
                project_scan_cache.clear()
            except OSError as exc:
                self.log(f"Project scan cache cleanup failed: {exc}")
            self.update_preview()
            return
        iip_limit = float(self.session.nonconv_cb_iip_limit)
        iir_limit = float(self.session.nonconv_cb_iir_limit)

        def work(log, cancel, progress):
            return project_scan_runner.scan_projects_cached(
                paths,
                current_path,
                iip_limit,
                iir_limit,
                float(self.session.high_voltage_limit_factor),
                dict(self.session.voltage_um_overrides_by_project),
                pni_case_mode_by_project={
                    path: self.session.pni_case_mode_enabled_by_project.get(
                        path, False
                    )
                    for path in paths
                },
                force=force,
                check_cancel=cancel.throw_if_cancelled,
                log=log,
                progress=progress,
            )

        title = "Rebuilding project cache" if force else "Checking project cache"
        self._start_background_task(title, work, self._project_scans_finished)

    def _project_scans_finished(self, result: project_scan_runner.ProjectScanBatch) -> None:
        current_path = result.current_path
        scans = result.scans
        self._clear_project_ui_caches(scans)
        known_paths = {project.path for project in self.session.projects}
        self.project_scans.update(
            {
                project_path: scan
                for project_path, scan in scans.items()
                if project_path in known_paths
            }
        )
        for project_path, scan in scans.items():
            if project_path not in known_paths:
                continue
            self._fault_types_by_project[project_path] = scan.fault_types_by_case_run
            metadata = sustained_sdpf_heatmap.metadata_from_cases(
                [case.name for case in scan.case_infos],
                self._fault_types_by_project[project_path],
            )
            if project_path not in self.session.sustained_sdpf_heatmap_settings_by_project:
                default_set = sustained_sdpf_heatmap.HeatmapSet(
                    sustained_sdpf_heatmap.default_heatmap_set_name(metadata),
                    sustained_sdpf_heatmap.HeatmapSettings().normalized(metadata),
                )
                self.session.sustained_sdpf_heatmap_settings_by_project[project_path] = (
                    sustained_sdpf_heatmap.heatmap_sets_to_mapping((default_set,))
                )
            else:
                existing_sets = list(
                    sustained_sdpf_heatmap.heatmap_sets_from_mapping(
                        self.session.sustained_sdpf_heatmap_settings_by_project[project_path]
                    )
                )
                migrated_sets = [
                    sustained_sdpf_heatmap.migrate_legacy_default_heatmap_set(
                        heatmap_set,
                        metadata,
                    )
                    if index == 0
                    else heatmap_set
                    for index, heatmap_set in enumerate(existing_sets)
                ]
                if migrated_sets != existing_sets:
                    self.session.sustained_sdpf_heatmap_settings_by_project[project_path] = (
                        sustained_sdpf_heatmap.heatmap_sets_to_mapping(migrated_sets)
                    )
        self.project_scans = {
            project_path: scan
            for project_path, scan in self.project_scans.items()
            if project_path in known_paths
        }
        self.dashboard_figures = {
            project_path: list(scan.dashboard_figures)
            for project_path, scan in self.project_scans.items()
            if scan.dashboard_figures
        }
        self._reconcile_project_high_voltage_overrides(scans)
        self.session.status_cache = {
            project_path: scan.chips
            for project_path, scan in self.project_scans.items()
        }
        self._update_voltage_options_from_scans()
        restore_path = current_path or self._current_project_path()
        self._loading = True
        try:
            self._reload_project_tree(restore_path=restore_path)
        finally:
            self._loading = False
        self._load_project_analysis_options(
            self._current_project_path(),
            load_catalog=False,
        )
        self._load_dashboard_figure_list(self._current_project_path())
        self._reload_project_exclusions()
        self.autosave()
        self.update_preview()

    def _update_voltage_options_from_scans(self) -> None:
        selected_project_paths = {
            project.path for project in self.session.projects if project.selected
        }
        discovered: set[str] = set()
        for project_path in selected_project_paths:
            scan = self.project_scans.get(project_path)
            if scan is not None:
                discovered.update(scan.available_voltages)
        if not discovered:
            return

        current_selected = set(self.session.voltages)
        selected = current_selected.intersection(discovered)
        for voltage in current_selected - discovered:
            mapped = {
                canonical_voltage_key(voltage, scan.voltage_configs)
                for project_path in selected_project_paths
                if (scan := self.project_scans.get(project_path)) is not None
            }
            mapped.discard(voltage)
            mapped.intersection_update(discovered)
            if len(mapped) == 1:
                selected.update(mapped)
        if not selected:
            selected = discovered
        options = self._sorted_voltages(discovered)
        current_options = set(self.voltage_checks)
        current_ui_selected = {
            voltage
            for voltage, check in self.voltage_checks.items()
            if check.isChecked()
        }
        if current_options == set(options) and current_ui_selected == selected:
            self._update_voltage_selector_state()
            return
        self._set_voltage_options(options, selected)

    def _refresh_project_status_after_action(
        self,
        project_paths: Iterable[str],
        *,
        refresh_dashboards: bool = False,
        refresh_envelopes: bool = False,
        refresh_plots: bool = False,
        refresh_reports: bool = False,
        refresh_high_voltage_exclusions: bool = False,
        dashboard_failed_paths: Iterable[str] = (),
    ) -> None:
        failed_paths = {
            str(Path(path).resolve()) for path in dashboard_failed_paths
        }
        paths = list(
            dict.fromkeys(
                [*(str(Path(path).resolve()) for path in project_paths), *failed_paths]
            )
        )
        self._clear_project_ui_caches(paths)
        for project_path in paths:
            scan = self.project_scans.get(project_path)
            if scan is None:
                continue
            previous_high_voltage = {
                (row.voltage, row.case, row.run, row.bus)
                for row in scan.high_voltage_exclusions
                if row.excluded
            }
            if project_path in failed_paths:
                scanner.mark_dashboard_changed(scan)
            else:
                scanner.refresh_project_scan_outputs(
                    scan,
                    refresh_dashboards=refresh_dashboards,
                    refresh_envelopes=refresh_envelopes,
                    refresh_plots=refresh_plots,
                    refresh_reports=refresh_reports,
                    refresh_high_voltage_exclusions=refresh_high_voltage_exclusions,
                    high_voltage_limit_factor=float(self.session.high_voltage_limit_factor),
                    voltage_um_overrides=self.session.voltage_um_overrides_by_project.get(
                        project_path,
                        {},
                    ),
                )
                if refresh_high_voltage_exclusions:
                    current_high_voltage = set(
                        normalize_high_voltage_exclusions(
                            [
                                (row.voltage, row.case, row.run, row.bus)
                                for row in scan.high_voltage_exclusions
                                if row.excluded
                            ]
                        )
                    )
                    overrides = set(
                        normalize_high_voltage_exclusions(
                            self.session.high_voltage_include_overrides_by_project.get(
                                project_path,
                                [],
                            )
                        )
                    )
                    current_high_voltage.difference_update(overrides)
                    new_count = len(
                        current_high_voltage
                        - set(normalize_high_voltage_exclusions(previous_high_voltage))
                    )
                    if new_count:
                        self.log(
                            f"{Path(project_path).name}: {new_count} additional high-voltage "
                            "exclusion(s) found by analysis, applied to this build, and marked checked."
                        )
            self.session.status_cache[project_path] = scan.chips

        if not paths:
            return
        try:
            project_scan_cache.update_project_scans(
                self.project_scans,
                paths,
                (
                    float(self.session.nonconv_cb_iip_limit),
                    float(self.session.nonconv_cb_iir_limit),
                ),
                high_voltage_limit_factor=float(self.session.high_voltage_limit_factor),
                voltage_um_overrides_by_project=dict(
                    self.session.voltage_um_overrides_by_project
                ),
                preserve_input_manifest=True,
            )
        except (OSError, TypeError, ValueError) as exc:
            self.log(f"Project scan cache could not be saved: {exc}")

        current_path = self._current_project_path()
        self._loading = True
        try:
            self._reload_project_tree(restore_path=current_path)
        finally:
            self._loading = False
        self._reload_project_exclusions()
        self.autosave()
        self.update_preview()

    def _select_project_path(self, project_path: str) -> bool:
        target_path = str(Path(project_path).resolve()).casefold()
        for row in range(self.project_tree.topLevelItemCount()):
            item = self.project_tree.topLevelItem(row)
            item_path = self._project_path_from_item(item)
            if item_path is not None and str(Path(item_path).resolve()).casefold() == target_path:
                self.project_tree.setCurrentItem(item)
                self._update_project_header()
                return True
        return False

    def scan_dashboard_figures(self) -> None:
        projects = self.selected_project_paths()
        if not projects:
            self.log("No checked projects for dashboard figure scan.")
            return

        def work(log, cancel, progress):
            result: dict[str, tuple[list[DashboardFigure], list[str]]] = {}
            progress(0, len(projects), "Scanning dashboard figures")
            for index, project_path in enumerate(projects, start=1):
                cancel.throw_if_cancelled()
                root = Path(project_path)
                log(f"Scanning dashboard figures without updating Excel data: {root.name}")
                figures, warnings = scanner.scan_dashboard_figures(root)
                result[project_path] = (figures, warnings)
                log(f"Dashboard figure scan complete: {root.name} | {len(figures)} figures")
                for warning in warnings:
                    log(warning)
                progress(index, len(projects), f"Scanned dashboard figures: {root.name}")
            return result

        self._start_background_task(
            "Scanning dashboard figures",
            work,
            self._dashboard_figures_scan_finished,
        )

    def refresh_dashboards(self) -> None:
        projects = self.selected_project_paths()
        if not projects:
            self.log("No checked projects for dashboard refresh.")
            return

        def work(log, cancel, progress):
            result: dict[str, tuple[list[DashboardFigure], list[str], bool]] = {}
            progress(0, len(projects), "Refreshing dashboards")
            for index, project_path in enumerate(projects, start=1):
                cancel.throw_if_cancelled()
                root = Path(project_path)
                log(f"Dashboard refresh started: {root.name}")
                try:
                    actions.refresh_dashboards(root, log)
                    refresh_succeeded = True
                except OperationCancelled:
                    raise
                except Exception as exc:
                    refresh_succeeded = False
                    log(f"Dashboard refresh failed for {root.name}: {exc}")

                cancel.throw_if_cancelled()
                log(f"Scanning available dashboard figures: {root.name}")
                figures, warnings = scanner.scan_dashboard_figures(root)
                result[project_path] = (figures, warnings, refresh_succeeded)
                log(f"Dashboard figure scan complete: {root.name} | {len(figures)} figures")
                for warning in warnings:
                    log(warning)
                progress(index, len(projects), f"Refreshed dashboards: {root.name}")
            return result

        self._start_background_task(
            "Refreshing dashboards",
            work,
            self._dashboard_refresh_finished,
        )

    def _dashboard_refresh_finished(
        self,
        result: dict[str, tuple[list[DashboardFigure], list[str], bool]],
    ) -> None:
        figures = {
            project_path: (project_figures, warnings)
            for project_path, (project_figures, warnings, _succeeded) in result.items()
        }
        successful = [path for path, value in result.items() if value[2]]
        failed = [path for path, value in result.items() if not value[2]]
        self._update_dashboard_figures(figures)
        self._refresh_project_status_after_action(
            successful,
            refresh_dashboards=True,
            dashboard_failed_paths=failed,
        )
        self._load_dashboard_figure_list(self._current_project_path())

    def _update_dashboard_figures(
        self,
        result: dict[str, tuple[list[DashboardFigure], list[str]]],
    ) -> None:
        for project_path, (figures, _warnings) in result.items():
            figures = list(figures)
            self.dashboard_figures[project_path] = figures
            scan = self.project_scans.get(project_path)
            if scan is not None:
                scan.dashboard_figures = list(figures)
            available_ids = {figure.id for figure in figures}
            if not self.session.dashboard_figure_apply_to_all:
                selection = self.session.dashboard_figure_selection_by_project.get(project_path)
                if selection is None:
                    selection = (
                        self.session.dashboard_figure_shared_selection
                        if self.session.dashboard_figure_shared_selection_initialized
                        else [figure.id for figure in figures]
                    )
                self.session.dashboard_figure_selection_by_project[project_path] = [
                    figure_id for figure_id in selection if figure_id in available_ids
                ]
        self._ensure_shared_dashboard_selection()

    def _dashboard_figures_scan_finished(
        self,
        result: dict[str, tuple[list[DashboardFigure], list[str]]],
    ) -> None:
        self._update_dashboard_figures(result)
        self._refresh_project_status_after_action(
            result,
            refresh_dashboards=True,
        )
        self._load_dashboard_figure_list(self._current_project_path())

    def run_full_analysis(self) -> None:
        selected = self._selected_work("Run analysis")
        if selected is None:
            return
        projects, scopes = selected
        voltages = list(self.session.voltages)
        events = list(self.session.events)
        if not self._ensure_voltage_um(projects, voltages):
            return
        dashboard_figure_ids_by_project = {
            project_path: self._dashboard_figure_ids_for_project(project_path)
            for project_path in projects
        }
        resonance_settings_by_project, sustained_settings_by_project = (
            self._analysis_settings_by_project(projects)
        )
        envelope_kwargs = self._envelope_build_kwargs(projects)
        envelope_kwargs["resonance_settings_by_project"] = resonance_settings_by_project
        envelope_kwargs["sustained_sdpf_settings_by_project"] = sustained_settings_by_project
        envelope_kwargs["sustained_sdpf_heatmap_settings_by_project"] = dict(
            self.session.sustained_sdpf_heatmap_settings_by_project
        )
        envelope_kwargs["sustained_sdpf_ranking_settings_by_project"] = (
            self._sustained_sdpf_ranking_settings_by_project()
        )

        def work(log, cancel, progress):
            log("Analysis started.")
            log(
                "Excel dashboard refresh is a separate action; existing dashboard files "
                "are used for reports."
            )
            prompt_log = self._frequency_prompting_log(log, cancel)
            written = actions.run_analysis_pipeline(
                projects,
                scopes,
                voltages,
                events,
                dashboard_figure_ids_by_project=dashboard_figure_ids_by_project,
                excel_waveform_exports_enabled=self.session.excel_waveform_exports_enabled,
                rms_settings_by_project={
                    path: rms_analysis.normalize_rms_settings(
                        self.session.rms_settings_by_project.get(path)
                    )
                    for path in projects
                },
                rms_catalog_context_by_project=self._rms_catalog_contexts_for_projects(projects),
                **envelope_kwargs,
                log=prompt_log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log(f"Analysis finished. Reports written: {len(written)}")
            return written

        self._start_background_task(
            "Running analysis",
            work,
            lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_envelopes=True,
                refresh_plots=True,
                refresh_reports=True,
                refresh_high_voltage_exclusions=True,
            ),
        )

    def build_envelopes_only(self) -> None:
        selected = self._selected_work("Build envelopes")
        if selected is None:
            return
        projects, scopes = selected
        voltages = list(self.session.voltages)
        if not self._ensure_voltage_um(projects, voltages):
            return
        resonance_settings_by_project, sustained_settings_by_project = (
            self._analysis_settings_by_project(projects)
        )
        envelope_kwargs = self._envelope_build_kwargs(projects)
        envelope_kwargs["resonance_settings_by_project"] = resonance_settings_by_project
        envelope_kwargs["sustained_sdpf_settings_by_project"] = sustained_settings_by_project

        def work(log, cancel, progress):
            log("Envelope build started.")
            prompt_log = self._frequency_prompting_log(log, cancel)
            written = actions.build_voltage_envelopes(
                projects,
                scopes,
                voltages,
                **envelope_kwargs,
                build_charts=False,
                log=prompt_log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log(f"Envelope data/check build complete: {len(written)} workbooks.")
            return written

        self._start_background_task(
            "Building envelope data/checks",
            work,
            lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_envelopes=True,
                refresh_high_voltage_exclusions=True,
            ),
        )

    def rebuild_heatmaps_only(self) -> None:
        selected = self._selected_work("Rebuild heatmaps")
        if selected is None:
            return
        projects, scopes = selected
        sustained_sdpf_settings = self._sustained_sdpf_settings()
        _resonance_settings_by_project, sustained_settings_by_project = (
            self._analysis_settings_by_project(projects)
        )
        heatmap_settings = dict(self.session.sustained_sdpf_heatmap_settings_by_project)

        def work(log, cancel, progress):
            log("Sustained SDPF heatmap rebuild started.")
            actions.rebuild_heatmaps(
                projects,
                scopes,
                sustained_sdpf_settings=sustained_sdpf_settings,
                sustained_sdpf_settings_by_project=sustained_settings_by_project,
                sustained_sdpf_heatmap_settings_by_project=heatmap_settings,
                event_times=dict(self.session.event_times),
                log=log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log("Sustained SDPF heatmap rebuild complete.")

        self._start_background_task(
            "Rebuilding heatmaps",
            work,
            lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_plots=True,
            ),
        )

    def rebuild_envelope_charts_only(self) -> None:
        selected = self._selected_work("Rebuild envelope charts")
        if selected is None:
            return
        projects, scopes = selected

        def work(log, cancel, progress):
            log("Envelope chart rebuild started.")
            written = actions.rebuild_envelope_charts(
                projects,
                scopes,
                self.session.voltages,
                **self._envelope_chart_kwargs(projects),
                log=log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log(f"Envelope chart rebuild complete: {len(written)} workbooks.")
            return written

        self._start_background_task(
            "Rebuilding envelope charts",
            work,
            lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_envelopes=True,
                refresh_high_voltage_exclusions=True,
            ),
        )

    def create_event_batches_only(self) -> None:
        def work(projects, scopes, log, cancel, progress):
            log("Event plot batch creation started.")
            written = actions.create_plot_batches(
                projects,
                scopes,
                self.session.voltages,
                self.session.events,
                dict(self.session.event_times),
                pni_case_mode_enabled_by_project={
                    path: self.session.pni_case_mode_enabled_by_project.get(
                        path, False
                    )
                    for path in projects
                },
                excel_waveform_exports_enabled=self.session.excel_waveform_exports_enabled,
                log=log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log(f"Event plot batch creation complete: {len(written)} workbooks.")
            return written

        self._start_selected_action("Create event batches", "Creating event plot batches", work)

    def render_event_plots_only(self) -> None:
        def work(projects, scopes, log, cancel, progress):
            log("Event plot rendering started.")
            actions.render_plot_batches(
                projects,
                scopes,
                self.session.events,
                pni_case_mode_enabled_by_project={
                    path: self.session.pni_case_mode_enabled_by_project.get(
                        path, False
                    )
                    for path in projects
                },
                log=log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log("Event plot rendering complete.")

        self._start_selected_action(
            "Render event plots",
            "Rendering event plots",
            work,
            lambda projects: lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_plots=True,
            ),
        )

    def rebuild_analysis_charts_only(self) -> None:
        def work(projects, scopes, log, cancel, progress):
            log("Analysis chart rebuild started.")
            written = actions.rebuild_analysis_charts(
                projects,
                scopes,
                **self._project_chart_axis_kwargs(projects),
                log=log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log(f"Analysis chart rebuild complete: {len(written)} workbooks.")
            return written

        self._start_selected_action(
            "Rebuild analysis charts",
            "Rebuilding analysis charts",
            work,
            lambda projects: lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_envelopes=True,
            ),
        )

    def create_analysis_batches_only(self) -> None:
        selected = self._selected_work("Create analysis batches")
        if selected is None:
            return
        projects, scopes = selected
        resonance_settings = self._resonance_settings()
        sustained_sdpf_settings = self._sustained_sdpf_settings()
        resonance_settings_by_project, sustained_settings_by_project = (
            self._analysis_settings_by_project(projects)
        )
        heatmap_settings = dict(self.session.sustained_sdpf_heatmap_settings_by_project)
        ranking_settings = self._sustained_sdpf_ranking_settings_by_project()

        def work(log, cancel, progress):
            log("Analysis plot batch creation started.")
            written = actions.create_plot_batches(
                projects,
                scopes,
                self.session.voltages,
                (),
                dict(self.session.event_times),
                resonance_settings=resonance_settings,
                sustained_sdpf_settings=sustained_sdpf_settings,
                resonance_settings_by_project=resonance_settings_by_project,
                sustained_sdpf_settings_by_project=sustained_settings_by_project,
                sustained_sdpf_heatmap_settings_by_project=heatmap_settings,
                sustained_sdpf_ranking_settings_by_project=ranking_settings,
                rms_settings_by_project={
                    path: rms_analysis.normalize_rms_settings(
                        self.session.rms_settings_by_project.get(path)
                    )
                    for path in projects
                },
                rms_catalog_context_by_project=self._rms_catalog_contexts_for_projects(projects),
                pni_case_mode_enabled_by_project={
                    path: self.session.pni_case_mode_enabled_by_project.get(
                        path, False
                    )
                    for path in projects
                },
                project_timing_by_project=self._project_timing_by_project(projects),
                excel_waveform_exports_enabled=self.session.excel_waveform_exports_enabled,
                log=log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log(f"Analysis plot batch creation complete: {len(written)} workbooks.")
            return written

        self._start_background_task("Creating analysis plot batches", work)

    def render_analysis_plots_only(self) -> None:
        selected = self._selected_work("Render analysis plots")
        if selected is None:
            return
        projects, scopes = selected
        resonance_settings = self._resonance_settings()
        sustained_sdpf_settings = self._sustained_sdpf_settings()
        resonance_settings_by_project, sustained_settings_by_project = (
            self._analysis_settings_by_project(projects)
        )
        heatmap_settings = dict(self.session.sustained_sdpf_heatmap_settings_by_project)
        ranking_settings = self._sustained_sdpf_ranking_settings_by_project()
        limit_overrides = dict(self.session.sustained_sdpf_limit_overrides_by_project)

        def work(log, cancel, progress):
            log("Analysis plot rendering started.")
            actions.render_plot_batches(
                projects,
                scopes,
                (),
                resonance_settings=resonance_settings,
                sustained_sdpf_settings=sustained_sdpf_settings,
                resonance_settings_by_project=resonance_settings_by_project,
                sustained_sdpf_settings_by_project=sustained_settings_by_project,
                sustained_sdpf_heatmap_settings_by_project=heatmap_settings,
                sustained_sdpf_ranking_settings_by_project=ranking_settings,
                event_times=dict(self.session.event_times),
                sustained_sdpf_limit_overrides_by_project=limit_overrides,
                sustained_voltage_keys=self.session.voltages,
                rms_settings_by_project={
                    path: rms_analysis.normalize_rms_settings(
                        self.session.rms_settings_by_project.get(path)
                    )
                    for path in projects
                },
                rms_catalog_context_by_project=self._rms_catalog_contexts_for_projects(projects),
                pni_case_mode_enabled_by_project={
                    path: self.session.pni_case_mode_enabled_by_project.get(
                        path, False
                    )
                    for path in projects
                },
                excel_waveform_exports_enabled=self.session.excel_waveform_exports_enabled,
                log=log,
                check_cancel=cancel.throw_if_cancelled,
                progress=progress,
            )
            log("Analysis plot rendering complete.")

        self._start_background_task(
            "Rendering analysis plots",
            work,
            lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_plots=True,
            ),
        )

    def build_reports_only(self) -> None:
        selected = self._selected_work("Build reports")
        if selected is None:
            return
        projects, scopes = selected
        voltages = list(self.session.voltages)
        events = list(self.session.events)
        resonance_settings = self._resonance_settings()
        sustained_sdpf_settings = self._sustained_sdpf_settings()
        resonance_settings_by_project, sustained_settings_by_project = (
            self._analysis_settings_by_project(projects)
        )
        heatmap_settings = dict(self.session.sustained_sdpf_heatmap_settings_by_project)
        ranking_settings = self._sustained_sdpf_ranking_settings_by_project()
        rms_settings = {
            path: rms_analysis.normalize_rms_settings(
                self.session.rms_settings_by_project.get(path)
            )
            for path in projects
        }

        def work(log, cancel, progress):
            log("Report rebuild started.")
            log("Report-only mode: no envelopes, batches, plot rendering, or dashboard update will run.")
            log("Using saved dashboard workbooks. Save manual Excel edits before rebuilding reports.")
            cancel.throw_if_cancelled()
            progress(0, len(projects), "Building reports")
            written = reporting.build_reports_from_existing_plots(
                projects,
                scopes,
                voltages,
                events,
                {
                    project_path: self._dashboard_figure_ids_for_project(project_path)
                    for project_path in projects
                },
                resonance_settings=resonance_settings,
                sustained_sdpf_settings=sustained_sdpf_settings,
                resonance_settings_by_project=resonance_settings_by_project,
                sustained_sdpf_settings_by_project=sustained_settings_by_project,
                sustained_sdpf_heatmap_settings_by_project=heatmap_settings,
                sustained_sdpf_ranking_settings_by_project=ranking_settings,
                render_heatmaps=False,
                rms_settings_by_project=rms_settings,
                rms_catalog_context_by_project=self._rms_catalog_contexts_for_projects(projects),
                pni_case_mode_enabled_by_project={
                    path: self.session.pni_case_mode_enabled_by_project.get(
                        path, False
                    )
                    for path in projects
                },
                project_timing_by_project=self._project_timing_by_project(projects),
                event_times=dict(self.session.event_times),
                log=log,
                check_cancel=cancel.throw_if_cancelled,
            )
            cancel.throw_if_cancelled()
            progress(len(projects), len(projects), "Reports ready")
            log(f"Report rebuild complete: {len(written)} files.")
            return written

        self._start_background_task(
            "Building reports",
            work,
            lambda _result: self._refresh_project_status_after_action(
                projects,
                refresh_reports=True,
            ),
        )

    def update_preview(self) -> None:
        projects = [project for project in self.session.projects if project.selected]
        scopes = [scope for scope in self.session.scopes if scope.selected]
        rows: list[tuple[ProjectEntry, ScopeEntry]] = [
            (project, scope) for project in projects for scope in scopes
        ]
        with self._table_bulk_update(self.preview_table):
            self.preview_table.setRowCount(len(rows))
            outputs_by_scope = {
                scope.folder: self._outputs_text(scope, self.session.events)
                for scope in scopes
            }
            missing_voltages_by_project: dict[str, list[str]] = {}
            for project in projects:
                scan = self.project_scans.get(project.path)
                missing_voltages_by_project[project.path] = (
                    [
                        voltage
                        for voltage in self.session.voltages
                        if voltage not in scan.available_voltages
                    ]
                    if scan is not None and scan.available_voltages
                    else []
                )
            for row_index, (project, scope) in enumerate(rows):
                scan = self.project_scans.get(project.path)
                preview = self._preview_for_scope(project.path, scan, scope) if scan else None
                cases = (
                    f"{preview.matched_count}/{preview.total_count}"
                    if preview is not None
                    else "not scanned"
                )
                warnings = preview.warning if preview is not None else ""
                if scan and "Missing Results" in scan.chips:
                    warnings = f"{warnings}; missing results".strip("; ")
                missing_voltages = missing_voltages_by_project[project.path]
                if missing_voltages:
                    warning = f"missing voltages: {', '.join(missing_voltages)}"
                    warnings = f"{warnings}; {warning}".strip("; ")
                outputs = outputs_by_scope[scope.folder]
                values = [project.name, scope.folder, cases, outputs, warnings]
                for column, value in enumerate(values):
                    item = QtWidgets.QTableWidgetItem(value)
                    item.setToolTip(value)
                    self.preview_table.setItem(row_index, column, item)

    def _preview_for_scope(
        self,
        project_path: str,
        scan: scanner.ProjectScan,
        scope: ScopeEntry,
    ) -> scanner.ScopePreview:
        key = (
            str(Path(project_path).resolve()),
            id(scan),
            scope.mode,
            tuple(scope.tokens),
        )
        preview = self._preview_cache.get(key)
        if preview is None:
            preview = scanner.preview_scope(scan, scope)
            self._preview_cache[key] = preview
        return preview

    def _outputs_text(self, scope: ScopeEntry, events: Iterable[str]) -> str:
        event_text = ", ".join(events) if events else "no events"
        return (
            f"Voltage_envelope/{scope.folder}; "
            f"Plots/Generated/{scope.folder}/({event_text}); "
            f"Reports/{scope.folder}"
        )

    def _resonance_settings(self) -> dict[str, object]:
        return resonance_checks.ResonanceSettings.from_session(self.session).to_mapping()

    def _sustained_sdpf_settings(self) -> dict[str, object]:
        return sustained_sdpf.SustainedSDPFSettings.from_session(self.session).to_mapping()

    def _sustained_sdpf_ranking_settings_by_project(self) -> dict[str, dict[str, bool]]:
        return {
            str(project): sustained_sdpf.SustainedSDPFRankingSettings.from_mapping(settings).to_mapping()
            for project, settings in self.session.sustained_sdpf_ranking_settings_by_project.items()
        }

    def _sustained_sdpf_heatmap_metadata(self, project_path: str):
        scan = self.project_scans.get(project_path)
        case_names = [case.name for case in scan.case_infos] if scan is not None else []
        fault_types = self._fault_types_by_project.get(project_path)
        if fault_types is None:
            fault_types = scan.fault_types_by_case_run if scan is not None else {}
            self._fault_types_by_project[project_path] = fault_types
        return sustained_sdpf_heatmap.metadata_from_cases(
            case_names,
            fault_types,
        )

    def _project_chart_axis_kwargs(self, project_paths: Iterable[str]) -> dict[str, object]:
        x_max_by_project: dict[str, float | None] = {}
        x_major_by_project: dict[str, float | None] = {}
        for raw_path in project_paths:
            project_path = str(Path(raw_path).resolve())
            scan = self.project_scans.get(project_path)
            x_max_by_project[project_path] = self.session.envelope_chart_x_max_overrides_by_project.get(
                project_path,
                scan.final_duration if scan is not None else None,
            )
            x_major_by_project[project_path] = self.session.envelope_chart_x_major_overrides_by_project.get(
                project_path
            )
        return {
            "envelope_chart_x_max_by_project": x_max_by_project,
            "envelope_chart_x_major_by_project": x_major_by_project,
        }

    def _envelope_chart_kwargs(self, project_paths: Iterable[str]) -> dict[str, object]:
        return {
            "event_times": dict(self.session.event_times),
            **self._project_chart_axis_kwargs(project_paths),
            "envelope_chart_y_limits_by_voltage": dict(self.session.envelope_chart_y_limits_by_voltage),
            "envelope_chart_show_sa_label": bool(self.session.envelope_chart_show_sa_label),
            "envelope_chart_move_labels": bool(self.session.envelope_chart_move_labels),
            "envelope_chart_top_left_cell": self.session.envelope_chart_top_left_cell,
            "envelope_chart_width": float(self.session.envelope_chart_width),
            "envelope_chart_height": float(self.session.envelope_chart_height),
        }

    def _project_timing_by_project(
        self,
        project_paths: Iterable[str],
    ) -> dict[str, dict[str, object]]:
        timings: dict[str, dict[str, object]] = {}
        for raw_path in project_paths:
            path = str(Path(raw_path).resolve())
            scan = self.project_scans.get(path)
            scanned_timing = (
                load_project_timing(path)
                if scan is None
                else None
            )
            use_input_frequency = self.session.envelope_project_frequency_auto_by_project.get(
                path, True
            )
            if use_input_frequency:
                frequency = (
                    scan.project_frequency
                    if scan is not None
                    else scanned_timing.frequency
                )
                if frequency is None:
                    frequency = float(self.session.envelope_fallback_frequency)
                    frequency_source = "shared Settings fallback"
                else:
                    frequency_source = "Input_Data!B16"
            else:
                frequency = self.session.envelope_project_frequency_overrides_by_project.get(
                    path
                )
                if frequency is None:
                    frequency = float(self.session.envelope_fallback_frequency)
                    frequency_source = "shared Settings fallback"
                else:
                    frequency_source = "project Settings override"
            timings[path] = {
                "frequency": frequency,
                "final_duration": (
                    scan.final_duration if scan is not None else scanned_timing.final_duration
                ),
                "switch_type": (
                    scan.switch_type if scan is not None else scanned_timing.switch_type
                ),
                "frequency_source": frequency_source,
            }
        return timings

    def _envelope_build_kwargs(self, project_paths: Iterable[str]) -> dict[str, object]:
        paths = [str(Path(path).resolve()) for path in project_paths]
        return {
            "envelope_workers": (
                None
                if self.session.envelope_workers_auto
                else int(self.session.envelope_workers)
            ),
            "envelope_time_step": float(self.session.envelope_time_step),
            "envelope_time_end": (
                None
                if self.session.envelope_time_end_auto
                else float(self.session.envelope_time_end)
            ),
            "envelope_fallback_frequency": float(self.session.envelope_fallback_frequency),
            **self._envelope_chart_kwargs(paths),
            "project_timing_by_project": self._project_timing_by_project(paths),
            "envelope_dashboard_csv_enabled_by_project": {
                path: self.session.envelope_dashboard_csv_enabled_by_project.get(
                    path, False
                )
                for path in paths
            },
            "pni_case_mode_enabled_by_project": {
                path: self.session.pni_case_mode_enabled_by_project.get(path, False)
                for path in paths
            },
            "voltage_configs_by_project": {
                path: scan.voltage_configs
                for path in paths
                if (scan := self.project_scans.get(path)) is not None
            },
            "sustained_sdpf_limits_by_project": {
                path: scan.sustained_sdpf_limits
                for path in paths
                if (scan := self.project_scans.get(path)) is not None
            },
            "nonconv_cases_by_project": {
                path: scan.nonconv_cases
                for path in paths
                if (scan := self.project_scans.get(path)) is not None
            },
            "high_voltage_limit_factor": float(self.session.high_voltage_limit_factor),
            "nonconv_cb_iip_limit": float(self.session.nonconv_cb_iip_limit),
            "nonconv_cb_iir_limit": float(self.session.nonconv_cb_iir_limit),
            "voltage_um_overrides_by_project": dict(self.session.voltage_um_overrides_by_project),
            "exclusions_by_project": self._effective_exclusions_by_project(),
            "high_voltage_proposals_by_project": self._high_voltage_proposals_by_project(paths),
            "high_voltage_include_overrides_by_project": {
                path: normalize_high_voltage_exclusions(
                    self.session.high_voltage_include_overrides_by_project.get(path, [])
                )
                for path in paths
                if self.session.high_voltage_include_overrides_by_project.get(path)
            },
            "resonance_settings": self._resonance_settings(),
            "sustained_sdpf_settings": self._sustained_sdpf_settings(),
            "sustained_sdpf_limit_overrides_by_project": dict(
                self.session.sustained_sdpf_limit_overrides_by_project
            ),
        }

    def _start_background_task(self, title: str, work, on_success=None) -> None:
        if self._busy:
            self.log(f"Busy: finish the current task before starting '{title}'.")
            return
        self._set_busy(True, title)
        self.log(f"{title} started.")
        self._frequency_fallback_prompted = False
        self._open_settings_after_task = False
        cancel_token = CancelToken()
        self._cancel_token = cancel_token
        worker = BackgroundTask(work, cancel_token, self, with_progress=True)
        self._worker = worker
        worker.message.connect(self._on_worker_message)
        worker.progress.connect(self._on_worker_progress)
        worker.succeeded.connect(lambda result: self._task_succeeded(title, result, on_success))
        worker.cancelled.connect(lambda: self._task_cancelled(title))
        worker.failed.connect(lambda message, details: self._task_failed(title, message, details))
        worker.finished.connect(self._worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def stop_current_task(self) -> None:
        if self._worker is None or not self._worker.isRunning():
            return
        self.log("Stop requested. Waiting for the current file/Excel operation to exit.")
        self.set_status("Stopping current task")
        if self._cancel_token is not None:
            self._cancel_token.cancel()
        self._worker.requestInterruption()

    def _on_worker_message(self, message: str) -> None:
        if message.startswith(FREQUENCY_FALLBACK_MESSAGE_PREFIX):
            self._handle_frequency_fallback_message(message)
            return
        self.set_status(message)
        self.log(message)

    def _on_worker_progress(self, current: int, total: int, message: str) -> None:
        if total <= 0:
            self.busy_progress.setRange(0, 0)
            self.set_status(message)
            return
        bounded_current = max(0, min(int(current), int(total)))
        self.busy_progress.setRange(0, int(total))
        self.busy_progress.setValue(bounded_current)
        self.set_status(f"{message} ({bounded_current}/{total})")

    def _frequency_prompting_log(self, log, cancel):
        def emit(message: str) -> None:
            if not message.startswith(FREQUENCY_FALLBACK_MESSAGE_PREFIX):
                log(message)
                return
            request = _FrequencyFallbackPrompt(message)
            self.frequency_fallback_prompt_requested.emit(request)
            request.done.wait()
            if request.action == "continue":
                return
            cancel.cancel()
            raise OperationCancelled()

        return emit

    def _show_frequency_fallback_prompt(self, request: _FrequencyFallbackPrompt) -> None:
        request.action = self._frequency_fallback_prompt_action(request.message)
        request.done.set()

    def _handle_frequency_fallback_message(self, message: str) -> None:
        action = self._frequency_fallback_prompt_action(message)
        if action == "continue":
            return
        if self._cancel_token is not None:
            self._cancel_token.cancel()
        if self._worker is not None:
            self._worker.requestInterruption()

    def _frequency_fallback_prompt_action(self, message: str) -> str:
        payload = message.removeprefix(FREQUENCY_FALLBACK_MESSAGE_PREFIX)
        project, frequency, context = (payload.split("|", 2) + ["", "", ""])[:3]
        warning = (
            f"Waveform frequency auto-detection failed; using shared Settings fallback "
            f"{frequency} Hz"
            f"{f' for {project}' if project else ''}"
            f"{f': {context}' if context else ''}"
        )
        self.set_status(warning)
        self.log(f"WARNING: {warning}")
        if self._frequency_fallback_prompted:
            return "continue"
        self._frequency_fallback_prompted = True

        message_box = QtWidgets.QMessageBox(self)
        message_box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        message_box.setWindowTitle("Frequency Detection Failed")
        message_box.setText(
            f"Waveform frequency auto-detection failed. The shared Settings fallback "
            f"of {frequency} Hz will be used."
        )
        message_box.setInformativeText(
            "This applies only when Input_Data!B16 has no valid project frequency. "
            "Continue only if the shared fallback is correct for the project. To change it, "
            "stop this run and open Settings."
        )
        continue_button = message_box.addButton(
            f"Continue with {frequency} Hz",
            QtWidgets.QMessageBox.ButtonRole.AcceptRole,
        )
        message_box.addButton("Stop run", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        settings_button = message_box.addButton(
            "Stop and open Settings",
            QtWidgets.QMessageBox.ButtonRole.ActionRole,
        )
        message_box.exec()
        clicked = message_box.clickedButton()
        if clicked is continue_button:
            return "continue"
        open_settings = clicked is settings_button
        self._open_settings_after_task = open_settings
        self.set_status("Stopping current task")
        self.log("Stop requested after frequency fallback warning.")
        return "settings" if open_settings else "stop"

    def _task_succeeded(self, title: str, result, on_success) -> None:
        self._set_busy(False, "Updating project status")
        self._worker = None
        self._cancel_token = None
        if on_success is not None:
            on_success(result)
        self.log(f"{title} finished.")
        if not self._busy:
            self.set_status("Ready")
            self._open_settings_if_requested()

    def _task_failed(self, title: str, message: str, details: str) -> None:
        self.log(f"{title} failed: {message}")
        self.log(f"{title} traceback:\n{details.rstrip()}")
        self._set_busy(False, f"{title} failed")
        self._worker = None
        self._cancel_token = None
        self._open_settings_if_requested()

    def _task_cancelled(self, title: str) -> None:
        self.log(f"{title} stopped by user.")
        self._set_busy(False, "Stopped")
        self._worker = None
        self._cancel_token = None
        self._open_settings_if_requested()

    def _worker_finished(self) -> None:
        if self._close_when_idle and self._background_workers_idle():
            QtCore.QTimer.singleShot(0, self.close)

    def _background_workers_idle(self) -> bool:
        return not (
            (self._worker is not None and self._worker.isRunning())
            or any(worker.isRunning() for worker, _cancel in self._rms_catalog_workers.values())
        )

    def _open_settings_if_requested(self) -> None:
        if not self._open_settings_after_task:
            return
        self._open_settings_after_task = False
        QtCore.QTimer.singleShot(0, lambda: self.open_settings_dialog("Envelope Build"))

    def _set_busy(self, busy: bool, status: str) -> None:
        self._busy = busy
        # Keep the preview panel enabled so the read-only log remains
        # interactive while the rest of the workspace is locked.
        self.left_workspace_splitter.setEnabled(not busy)
        self.preview_table.setEnabled(not busy)
        self.dashboard_figure_apply_all_checkbox.setEnabled(not busy)
        self.dashboard_figure_list.setEnabled(not busy)
        for index in range(1, self.workspace_splitter.count()):
            handle = self.workspace_splitter.handle(index)
            if handle is not None:
                handle.setEnabled(not busy)
        self.scan_dashboard_figures_button.setEnabled(not busy)
        self.refresh_dashboards_button.setEnabled(not busy)
        self.run_full_button.setEnabled(not busy)
        self.build_reports_button.setEnabled(not busy)
        self.settings_button.setEnabled(not busy)
        self.build_envelopes_button.setEnabled(not busy)
        self.rebuild_heatmaps_button.setEnabled(not busy)
        self.rebuild_envelope_charts_button.setEnabled(not busy)
        self.create_event_batches_button.setEnabled(not busy)
        self.render_event_plots_button.setEnabled(not busy)
        self.rebuild_analysis_charts_button.setEnabled(not busy)
        self.create_analysis_batches_button.setEnabled(not busy)
        self.render_analysis_plots_button.setEnabled(not busy)
        self.voltage_button.setEnabled(not busy)
        if self.all_voltages_check is not None:
            self.all_voltages_check.setEnabled(not busy and bool(self.voltage_checks))
        for check in self.voltage_checks.values():
            check.setEnabled(not busy)
        for check in self.event_checks.values():
            check.setEnabled(not busy)
        for check in self.resonance_checkboxes.values():
            check.setEnabled(not busy)
        self.sustained_sdpf_checkbox.setEnabled(not busy)
        rms_available = bool(self._current_project_path() and self.rms_element_checks)
        self.rms_checkbox.setEnabled(not busy and rms_available)
        self.rms_button.setEnabled(not busy and rms_available)
        for check in self.rms_quantity_checks.values():
            check.setEnabled(not busy)
        if self.rms_real_checkbox is not None:
            self.rms_real_checkbox.setEnabled(not busy)
        for check in self.rms_element_checks.values():
            check.setEnabled(not busy)
        if self.rms_switching_time_list is not None:
            self.rms_switching_time_list.setEnabled(not busy)
        if self.rms_switching_time_all_check is not None:
            self.rms_switching_time_all_check.setEnabled(not busy)
        for edit in (
            self.rms_switching_time_start_edit,
            self.rms_switching_time_end_edit,
        ):
            if edit is not None:
                edit.setEnabled(not busy)
        if not busy:
            self._update_rms_selector_state()
        if busy:
            self.busy_progress.setRange(0, 0)
            self.busy_progress.setValue(0)
        else:
            self.busy_progress.reset()
        self.busy_progress.setVisible(busy)
        self.stop_button.setEnabled(busy)
        self.set_status(status)
        if busy:
            QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        else:
            QtWidgets.QApplication.restoreOverrideCursor()

    def set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.statusBar().clearMessage()

    def log(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        scrollbar = self.log_edit.verticalScrollBar()
        previous_value = scrollbar.value()
        was_at_bottom = previous_value >= scrollbar.maximum()
        self.log_edit.appendPlainText(f"[{timestamp}] {message}")
        if was_at_bottom:
            scrollbar.setValue(scrollbar.maximum())
        else:
            scrollbar.setValue(min(previous_value, scrollbar.maximum()))

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override name
        if self._worker is not None and self._worker.isRunning():
            self._close_when_idle = True
            self.stop_current_task()
            event.ignore()
            return
        if self._rms_catalog_workers:
            self._close_when_idle = True
            self._cancel_rms_catalog_workers()
            event.ignore()
            return
        if self._autosave_timer.isActive():
            self._autosave_timer.stop()
            self._save_autosave_now()
        self._layout_save_timer.stop()
        self._save_splitter_layout()
        super().closeEvent(event)
