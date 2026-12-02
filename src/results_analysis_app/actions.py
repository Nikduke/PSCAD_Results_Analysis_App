from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
import time
from typing import Any

from results_analysis_app import analysis_engine
from results_analysis_app import resonance_checks
from results_analysis_app import rms_analysis
from results_analysis_app import sustained_sdpf
from results_analysis_app import voltage_envelope
from results_analysis_app.envelope_chart import create_combined_envelope_plot, create_resonance_check_charts
from results_analysis_app.common import LogFn, ProgressFn, log_message as _log
from results_analysis_app.exclusions import ExclusionRule
from results_analysis_app.excel import EXCEL_AUTOMATION_ERRORS, excel_app
from results_analysis_app.models import (
    DEFAULT_ENVELOPE_CHART_HEIGHT,
    DEFAULT_ENVELOPE_CHART_WIDTH,
    ScopeEntry,
)
from results_analysis_app.project_config import ProjectTiming, load_project_frequency
from results_analysis_app.reporting import build_reports_from_existing_plots


def _project_value(values: dict[str, object] | None, root: Path):
    return (values or {}).get(str(root))


def ensure_output_tree(
    project_root: str | Path,
    scopes: Iterable[ScopeEntry],
) -> None:
    """Create output roots needed for selected scopes and batch workbooks."""
    root = Path(project_root).resolve()
    for scope in scopes:
        for folder in (
            root / "Voltage_envelope" / scope.folder,
            root / "Reports" / scope.folder,
        ):
            folder.mkdir(parents=True, exist_ok=True)

    batch_dir = root / "Plots" / "Plot_batch"
    batch_dir.mkdir(parents=True, exist_ok=True)


def refresh_dashboards(project_root: str | Path, log: LogFn | None = None) -> None:
    """Refresh Excel dashboard workbooks anywhere under ProjectRoot/Dashboards."""
    dashboard_root = Path(project_root).resolve() / "Dashboards"
    if not dashboard_root.is_dir():
        raise FileNotFoundError(f"Dashboard folder not found: {dashboard_root}")

    workbooks = [
        path
        for path in sorted(
            dashboard_root.rglob("*"),
            key=lambda item: str(item.relative_to(dashboard_root)).casefold(),
        )
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xlsb"}
        and not path.name.startswith("~$")
    ]
    if not workbooks:
        raise FileNotFoundError(f"No dashboard workbooks found under {dashboard_root}")

    with excel_app() as excel:
        _log(log, "Starting Microsoft Excel in the background.")
        for workbook_path in workbooks:
            workbook_label = workbook_path.relative_to(dashboard_root).as_posix()
            _log(log, f"Opening dashboard workbook: {workbook_label}")
            workbook = excel.Workbooks.Open(str(workbook_path), UpdateLinks=0, ReadOnly=False)
            try:
                _log(log, f"Refreshing data connections: {workbook_label}")
                workbook.RefreshAll()
                try:
                    _log(log, f"Waiting for Excel queries to finish: {workbook_label}")
                    excel.CalculateUntilAsyncQueriesDone()
                except EXCEL_AUTOMATION_ERRORS as exc:
                    _log(log, f"Excel query wait skipped: {workbook_label} | {exc}")
                time.sleep(0.2)
                _log(log, f"Saving refreshed dashboard: {workbook_label}")
                workbook.Save()
            finally:
                _log(log, f"Closing dashboard workbook: {workbook_label}")
                workbook.Close(SaveChanges=True)


def build_voltage_envelopes(
    project_roots: Iterable[str | Path],
    scopes: Iterable[ScopeEntry],
    voltages: Iterable[str],
    envelope_workers: int | None = None,
    envelope_time_step: float | None = None,
    envelope_time_end: float | None = None,
    envelope_fallback_frequency: float | None = None,
    envelope_chart_x_max_by_project: dict[str, float | None] | None = None,
    envelope_chart_x_major_by_project: dict[str, float | None] | None = None,
    envelope_chart_y_limits_by_voltage: dict[str, dict[str, float | None]] | None = None,
    envelope_chart_show_sa_label: bool = False,
    envelope_chart_move_labels: bool = True,
    envelope_chart_top_left_cell: str | None = None,
    envelope_chart_width: float | None = None,
    envelope_chart_height: float | None = None,
    high_voltage_limit_factor: float | None = None,
    nonconv_cb_iip_limit: float | None = None,
    nonconv_cb_iir_limit: float | None = None,
    event_times: dict[str, float] | None = None,
    project_timing_by_project: dict[str, dict[str, Any]] | None = None,
    voltage_um_overrides_by_project: dict[str, dict[str, float]] | None = None,
    exclusions_by_project: dict[str, list[ExclusionRule]] | None = None,
    high_voltage_proposals_by_project: dict[str, list[dict[str, object]]] | None = None,
    high_voltage_include_overrides_by_project: dict[
        str, list[tuple[str, str, int, str]]
    ] | None = None,
    resonance_settings: dict[str, object] | None = None,
    build_charts: bool = True,
    log: LogFn | None = None,
    check_cancel: Callable[[], None] | None = None,
    sustained_sdpf_settings: dict[str, object] | None = None,
    sustained_sdpf_limit_overrides_by_project: dict[str, dict[str, dict[str, float]]] | None = None,
    voltage_configs_by_project: dict[str, dict[str, Any]] | None = None,
    sustained_sdpf_limits_by_project: dict[str, dict[str, Any]] | None = None,
    nonconv_cases_by_project: dict[str, list[Any]] | None = None,
    resonance_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    sustained_sdpf_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    envelope_dashboard_csv_enabled_by_project: Mapping[str, bool] | None = None,
    pni_case_mode_enabled_by_project: Mapping[str, bool] | None = None,
    progress: ProgressFn | None = None,
) -> list[Path]:
    """Build scope-aware voltage envelope workbooks for selected projects."""
    roots = list(project_roots)
    selected_scopes = list(scopes)
    selected_voltages = list(voltages)
    outputs: list[Path] = []
    progress_total = max(1, len(roots)) * 100
    if progress is not None:
        progress(0, progress_total, "Building voltage envelopes")
    for index, project_root in enumerate(roots, start=1):
        root = Path(project_root).resolve()
        ensure_output_tree(root, selected_scopes)
        _log(log, f"Building voltage envelopes: {root.name}")
        project_key = str(root)

        def project_progress(current: int, total: int, message: str) -> None:
            if progress is None:
                return
            fraction = 1.0 if total <= 0 else max(0.0, min(1.0, current / total))
            progress(
                (index - 1) * 100 + int(round(fraction * 100)),
                progress_total,
                message,
            )

        root_resonance_settings = (resonance_settings_by_project or {}).get(
            project_key,
            resonance_settings,
        )
        root_sustained_settings = (sustained_sdpf_settings_by_project or {}).get(
            project_key,
            sustained_sdpf_settings,
        )
        raw_timing = _project_value(project_timing_by_project, root)
        project_timing = (
            ProjectTiming(**raw_timing)
            if isinstance(raw_timing, dict)
            else None
        )
        outputs.extend(
            voltage_envelope.build_voltage_envelopes(
                root,
                selected_scopes,
                selected_voltages,
                log=log,
                check_cancel=check_cancel,
                envelope_workers=envelope_workers,
                exclusions=(exclusions_by_project or {}).get(project_key, []),
                high_voltage_proposals=(high_voltage_proposals_by_project or {}).get(
                    project_key,
                    [],
                ),
                high_voltage_include_overrides=(
                    high_voltage_include_overrides_by_project or {}
                ).get(project_key, []),
                envelope_time_step=envelope_time_step,
                envelope_time_end=envelope_time_end,
                envelope_fallback_frequency=envelope_fallback_frequency,
                envelope_chart_x_max=_project_value(envelope_chart_x_max_by_project, root),
                envelope_chart_x_major=_project_value(envelope_chart_x_major_by_project, root),
                envelope_chart_y_limits_by_voltage=envelope_chart_y_limits_by_voltage,
                envelope_chart_show_sa_label=envelope_chart_show_sa_label,
                envelope_chart_move_labels=envelope_chart_move_labels,
                envelope_chart_top_left_cell=envelope_chart_top_left_cell,
                envelope_chart_width=envelope_chart_width,
                envelope_chart_height=envelope_chart_height,
                high_voltage_limit_factor=high_voltage_limit_factor,
                nonconv_cb_iip_limit=nonconv_cb_iip_limit,
                nonconv_cb_iir_limit=nonconv_cb_iir_limit,
                event_times=event_times,
                project_timing=project_timing,
                voltage_um_overrides=(voltage_um_overrides_by_project or {}).get(project_key, {}),
                resonance_settings=root_resonance_settings,
                sustained_sdpf_settings=root_sustained_settings,
                sustained_sdpf_limit_overrides=(
                    sustained_sdpf_limit_overrides_by_project or {}
                ).get(project_key, {}),
                voltage_configs=(voltage_configs_by_project or {}).get(project_key),
                sustained_sdpf_limits_by_voltage=(sustained_sdpf_limits_by_project or {}).get(project_key),
                nonconv_cases=(nonconv_cases_by_project or {}).get(project_key),
                create_dashboard_csvs=bool(
                    (envelope_dashboard_csv_enabled_by_project or {}).get(
                        project_key, False
                    )
                ),
                pni_case_mode=bool(
                    (pni_case_mode_enabled_by_project or {}).get(
                        project_key, False
                    )
                ),
                build_charts=build_charts,
                progress=project_progress,
            )
        )
        if progress is not None:
            progress(index * 100, progress_total, f"Built envelopes: {root.name}")
    return outputs


def rebuild_envelope_charts(
    project_roots: Iterable[str | Path],
    scopes: Iterable[ScopeEntry],
    voltages: Iterable[str],
    event_times: dict[str, float] | None = None,
    envelope_chart_x_max_by_project: dict[str, float | None] | None = None,
    envelope_chart_x_major_by_project: dict[str, float | None] | None = None,
    envelope_chart_y_limits_by_voltage: dict[str, dict[str, float | None]] | None = None,
    envelope_chart_show_sa_label: bool = False,
    envelope_chart_move_labels: bool = True,
    envelope_chart_top_left_cell: str | None = None,
    envelope_chart_width: float | None = None,
    envelope_chart_height: float | None = None,
    log: LogFn | None = None,
    check_cancel: Callable[[], None] | None = None,
    progress: ProgressFn | None = None,
) -> list[Path]:
    """Recreate combined envelope plot workbooks from existing envelope workbooks."""
    selected_scopes = list(scopes)
    selected_voltages = [str(voltage) for voltage in voltages]
    chart_size = {
        "width": float(envelope_chart_width or DEFAULT_ENVELOPE_CHART_WIDTH),
        "height": float(envelope_chart_height or DEFAULT_ENVELOPE_CHART_HEIGHT),
    }
    roots = list(project_roots)
    outputs: list[Path] = []
    total = len(roots) * len(selected_scopes) * len(selected_voltages)
    completed = 0
    if progress is not None:
        progress(0, total, "Rebuilding envelope charts")
    with excel_app() as excel:
        for project_root in roots:
            root = Path(project_root).resolve()
            chart_x_max = _project_value(envelope_chart_x_max_by_project, root)
            chart_x_major = _project_value(envelope_chart_x_major_by_project, root)
            ensure_output_tree(root, selected_scopes)
            _log(log, f"Rebuilding envelope charts: {root.name}")
            for scope in selected_scopes:
                for voltage in selected_voltages:
                    if check_cancel is not None:
                        check_cancel()
                    input_path = root / "Voltage_envelope" / scope.folder / f"MM_{voltage}.xlsx"
                    if not input_path.exists():
                        _log(log, f"Envelope workbook missing, skipped: {input_path.name}")
                        completed += 1
                        if progress is not None:
                            progress(
                                completed,
                                total,
                                f"Checked envelope chart: {root.name} / {scope.folder} / {voltage} kV",
                            )
                        continue
                    output_path = input_path.with_name(f"{input_path.stem}_with_combined_plot.xlsx")
                    _log(log, f"Rebuilding envelope chart: {scope.folder} / {input_path.name}")
                    outputs.append(
                        create_combined_envelope_plot(
                            input_path,
                            output_path,
                            excel,
                            axis_limits_override={
                                "x_max": chart_x_max,
                                "x_major": chart_x_major,
                            },
                            axis_limits_by_voltage=envelope_chart_y_limits_by_voltage,
                            event_times=event_times,
                            show_sa_label=envelope_chart_show_sa_label,
                            move_labels=envelope_chart_move_labels,
                            chart_top_left_cell=envelope_chart_top_left_cell,
                            chart_size=chart_size,
                        )
                    )
                    completed += 1
                    if progress is not None:
                        progress(
                            completed,
                            total,
                            f"Rebuilt envelope chart: {root.name} / {scope.folder} / {voltage} kV",
                        )
    return outputs


def rebuild_analysis_charts(
    project_roots: Iterable[str | Path],
    scopes: Iterable[ScopeEntry],
    envelope_chart_x_max_by_project: dict[str, float | None] | None = None,
    envelope_chart_x_major_by_project: dict[str, float | None] | None = None,
    log: LogFn | None = None,
    check_cancel: Callable[[], None] | None = None,
    progress: ProgressFn | None = None,
) -> list[Path]:
    """Recreate chart sheets inside existing resonance check workbooks."""
    selected_scopes = list(scopes)
    roots = list(project_roots)
    outputs: list[Path] = []
    total = len(roots) * len(selected_scopes)
    completed = 0
    if progress is not None:
        progress(0, total, "Rebuilding analysis charts")
    try:
        with excel_app() as excel:
            for project_root in roots:
                root = Path(project_root).resolve()
                chart_x_max = _project_value(envelope_chart_x_max_by_project, root)
                chart_x_major = _project_value(envelope_chart_x_major_by_project, root)
                _log(log, f"Rebuilding analysis charts: {root.name}")
                for scope in selected_scopes:
                    if check_cancel is not None:
                        check_cancel()
                    workbook_path = root / "Voltage_envelope" / scope.folder / resonance_checks.WORKBOOK_NAME
                    if not workbook_path.exists():
                        _log(log, f"Analysis workbook missing, skipped: {scope.folder} / {resonance_checks.WORKBOOK_NAME}")
                        completed += 1
                        if progress is not None:
                            progress(
                                completed,
                                total,
                                f"Checked analysis chart: {root.name} / {scope.folder}",
                            )
                        continue
                    if create_resonance_check_charts(
                        workbook_path,
                        excel,
                        x_max=chart_x_max,
                        x_major=chart_x_major,
                    ):
                        outputs.append(workbook_path)
                        _log(log, f"Rebuilt analysis charts: {scope.folder} / {resonance_checks.WORKBOOK_NAME}")
                    else:
                        _log(log, f"No analysis chart sheets found: {scope.folder} / {resonance_checks.WORKBOOK_NAME}")
                    completed += 1
                    if progress is not None:
                        progress(
                            completed,
                            total,
                            f"Rebuilt analysis chart: {root.name} / {scope.folder}",
                        )
    except EXCEL_AUTOMATION_ERRORS as exc:
        _log(log, f"Excel chart styling unavailable; analysis chart rebuild skipped: {exc}")
    return outputs


def create_plot_batches(
    project_roots: Iterable[str | Path],
    scopes: Iterable[ScopeEntry],
    voltages: Iterable[str],
    events: Iterable[str],
    event_times: dict[str, float] | None = None,
    resonance_settings: dict[str, object] | None = None,
    log: LogFn | None = None,
    check_cancel: Callable[[], None] | None = None,
    sustained_sdpf_settings: dict[str, object] | None = None,
    sustained_sdpf_heatmap_settings_by_project: dict[str, object] | None = None,
    sustained_sdpf_ranking_settings_by_project: dict[str, object] | None = None,
    sustained_payloads_by_scope: Mapping[str, Mapping[str, Any]] | None = None,
    excel_waveform_exports_enabled: bool = True,
    sustained_cache_validations_by_scope: Mapping[
        str, sustained_sdpf.SustainedSDPFCacheValidation
    ] | None = None,
    rms_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    resonance_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    sustained_sdpf_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    rms_catalog_context_by_project: Mapping[str, Any] | None = None,
    project_timing_by_project: Mapping[str, Mapping[str, Any]] | None = None,
    rms_selections_by_project: Mapping[
        str, Iterable[rms_analysis.RMSSelection]
    ] | None = None,
    pni_case_mode_enabled_by_project: Mapping[str, bool] | None = None,
    progress: ProgressFn | None = None,
) -> list[Path]:
    """Create scope/event plot batch workbooks from existing envelope workbooks."""
    roots = list(project_roots)
    selected_scopes = list(scopes)
    selected_voltages = list(voltages)
    selected_events = list(events)
    outputs: list[Path] = []
    if progress is not None:
        progress(0, len(roots), "Creating plot batches")
    for index, project_root in enumerate(roots, start=1):
        root = Path(project_root).resolve()
        root_resonance_settings = (resonance_settings_by_project or {}).get(
            str(root),
            resonance_settings,
        )
        root_sustained_settings = (sustained_sdpf_settings_by_project or {}).get(
            str(root),
            sustained_sdpf_settings,
        )
        ensure_output_tree(root, selected_scopes)
        _log(log, f"Creating plot batches: {root.name}")
        outputs.extend(
            analysis_engine.create_plot_batches(
                root,
                selected_scopes,
                selected_voltages,
                selected_events,
                event_times,
                root_resonance_settings,
                log,
                check_cancel,
                sustained_sdpf_settings=root_sustained_settings,
                sustained_sdpf_heatmap_settings_by_project=sustained_sdpf_heatmap_settings_by_project,
                sustained_sdpf_ranking_settings=(
                    sustained_sdpf_ranking_settings_by_project or {}
                ).get(str(root)),
                sustained_payloads_by_scope=sustained_payloads_by_scope,
                excel_waveform_exports_enabled=excel_waveform_exports_enabled,
                sustained_cache_validations_by_scope=sustained_cache_validations_by_scope,
                rms_settings=(rms_settings_by_project or {}).get(str(root)),
                rms_catalog_context=(rms_catalog_context_by_project or {}).get(str(root)),
                rms_frequency_hz=(
                    (project_timing_by_project or {}).get(str(root), {}).get("frequency")
                ),
                rms_selections=(rms_selections_by_project or {}).get(str(root)),
                pni_case_mode=bool(
                    (pni_case_mode_enabled_by_project or {}).get(str(root), False)
                ),
            )
        )
        if progress is not None:
            progress(index, len(roots), f"Created plot batches: {root.name}")
    return outputs


def render_plot_batches(
    project_roots: Iterable[str | Path],
    scopes: Iterable[ScopeEntry],
    events: Iterable[str],
    resonance_settings: dict[str, object] | None = None,
    log: LogFn | None = None,
    check_cancel: Callable[[], None] | None = None,
    sustained_sdpf_settings: dict[str, object] | None = None,
    sustained_sdpf_heatmap_settings_by_project: dict[str, object] | None = None,
    sustained_sdpf_ranking_settings_by_project: dict[str, object] | None = None,
    event_times: dict[str, float] | None = None,
    sustained_sdpf_limit_overrides_by_project: dict[str, dict[str, dict[str, float]]] | None = None,
    sustained_payloads_by_scope: Mapping[str, Mapping[str, Any]] | None = None,
    sustained_voltage_keys: Iterable[str] | None = None,
    excel_waveform_exports_enabled: bool = True,
    sustained_cache_validations_by_scope: Mapping[
        str, sustained_sdpf.SustainedSDPFCacheValidation
    ] | None = None,
    rms_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    resonance_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    sustained_sdpf_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    rms_catalog_context_by_project: Mapping[str, Any] | None = None,
    pni_case_mode_enabled_by_project: Mapping[str, bool] | None = None,
    progress: ProgressFn | None = None,
) -> None:
    """Render existing scope/event plot batches into generated plot folders."""
    roots = list(project_roots)
    selected_scopes = list(scopes)
    base_events = list(events)
    analysis_events = {
        "Sustained_SDPF",
        *(
            resonance_checks.plot_event_name(check, voltage_type)
            for check in resonance_checks.DEFAULT_RESONANCE_CHECKS
            for voltage_type in resonance_checks.VOLTAGE_TYPES
        ),
    }
    base_events = [event for event in base_events if event not in analysis_events]
    rms_by_project = rms_settings_by_project or {}
    if progress is not None:
        progress(0, len(roots), "Rendering plot batches")
    for index, project_root in enumerate(roots, start=1):
        root = Path(project_root).resolve()
        root_resonance_settings = (resonance_settings_by_project or {}).get(
            str(root),
            resonance_settings,
        )
        root_sustained_settings = (sustained_sdpf_settings_by_project or {}).get(
            str(root),
            sustained_sdpf_settings,
        )
        selected_events = [
            *base_events,
            *resonance_checks.selected_plot_events(root_resonance_settings),
        ]
        if sustained_sdpf.SustainedSDPFSettings.from_mapping(root_sustained_settings).enabled:
            selected_events.append("Sustained_SDPF")
        ensure_output_tree(root, selected_scopes)
        _log(log, f"Rendering plot batches: {root.name}")
        analysis_engine.render_plot_batches(
            root,
            selected_scopes,
            selected_events,
            log,
            check_cancel,
            sustained_sdpf_settings=root_sustained_settings,
            sustained_sdpf_heatmap_settings=(sustained_sdpf_heatmap_settings_by_project or {}).get(str(root)),
            sustained_sdpf_ranking_settings=(
                sustained_sdpf_ranking_settings_by_project or {}
            ).get(str(root)),
            event_times=event_times,
            sustained_sdpf_limit_overrides=(sustained_sdpf_limit_overrides_by_project or {}).get(str(root)),
            sustained_payloads_by_scope=sustained_payloads_by_scope,
            sustained_voltage_keys=sustained_voltage_keys,
            excel_waveform_exports_enabled=excel_waveform_exports_enabled,
            sustained_cache_validations_by_scope=sustained_cache_validations_by_scope,
            rms_settings=rms_by_project.get(str(root)),
            rms_catalog_context=(rms_catalog_context_by_project or {}).get(str(root)),
            pni_case_mode=bool(
                (pni_case_mode_enabled_by_project or {}).get(str(root), False)
            ),
        )
        if progress is not None:
            progress(index, len(roots), f"Rendered plot batches: {root.name}")


def rebuild_heatmaps(
    project_roots: Iterable[str | Path],
    scopes: Iterable[ScopeEntry],
    sustained_sdpf_settings: dict[str, object] | None = None,
    sustained_sdpf_heatmap_settings_by_project: dict[str, object] | None = None,
    event_times: dict[str, float] | None = None,
    log: LogFn | None = None,
    check_cancel: Callable[[], None] | None = None,
    sustained_sdpf_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    progress: ProgressFn | None = None,
) -> None:
    """Regenerate Sustained SDPF heatmaps without rendering other plots."""
    roots = list(project_roots)
    selected_scopes = list(scopes)
    if progress is not None:
        progress(0, len(roots), "Rebuilding Sustained SDPF heatmaps")
    for index, project_root in enumerate(roots, start=1):
        root = Path(project_root).resolve()
        root_sustained_settings = (sustained_sdpf_settings_by_project or {}).get(
            str(root),
            sustained_sdpf_settings,
        )
        _log(log, f"Rebuilding Sustained SDPF heatmaps: {root.name}")
        analysis_engine.render_sustained_heatmaps(
            root,
            selected_scopes,
            log=log,
            check_cancel=check_cancel,
            sustained_sdpf_settings=root_sustained_settings,
            sustained_sdpf_heatmap_settings=(sustained_sdpf_heatmap_settings_by_project or {}).get(str(root)),
            event_times=event_times,
            force=True,
        )
        if progress is not None:
            progress(index, len(roots), f"Rebuilt heatmaps: {root.name}")


def run_analysis_pipeline(
    project_roots: Iterable[str | Path],
    scopes: Iterable[ScopeEntry],
    voltages: Iterable[str],
    events: Iterable[str],
    event_times: dict[str, float] | None = None,
    dashboard_figure_ids_by_project: Mapping[str, Iterable[str]] | None = None,
    envelope_workers: int | None = None,
    envelope_time_step: float | None = None,
    envelope_time_end: float | None = None,
    envelope_fallback_frequency: float | None = None,
    envelope_chart_x_max_by_project: dict[str, float | None] | None = None,
    envelope_chart_x_major_by_project: dict[str, float | None] | None = None,
    envelope_chart_y_limits_by_voltage: dict[str, dict[str, float | None]] | None = None,
    envelope_chart_show_sa_label: bool = False,
    envelope_chart_move_labels: bool = True,
    envelope_chart_top_left_cell: str | None = None,
    envelope_chart_width: float | None = None,
    envelope_chart_height: float | None = None,
    high_voltage_limit_factor: float | None = None,
    nonconv_cb_iip_limit: float | None = None,
    nonconv_cb_iir_limit: float | None = None,
    project_timing_by_project: dict[str, dict[str, Any]] | None = None,
    voltage_um_overrides_by_project: dict[str, dict[str, float]] | None = None,
    exclusions_by_project: dict[str, list[ExclusionRule]] | None = None,
    high_voltage_proposals_by_project: dict[str, list[dict[str, object]]] | None = None,
    high_voltage_include_overrides_by_project: dict[
        str, list[tuple[str, str, int, str]]
    ] | None = None,
    resonance_settings: dict[str, object] | None = None,
    log: LogFn | None = None,
    check_cancel: Callable[[], None] | None = None,
    sustained_sdpf_settings: dict[str, object] | None = None,
    sustained_sdpf_limit_overrides_by_project: dict[str, dict[str, dict[str, float]]] | None = None,
    sustained_sdpf_heatmap_settings_by_project: dict[str, object] | None = None,
    sustained_sdpf_ranking_settings_by_project: dict[str, object] | None = None,
    voltage_configs_by_project: dict[str, dict[str, Any]] | None = None,
    sustained_sdpf_limits_by_project: dict[str, dict[str, Any]] | None = None,
    nonconv_cases_by_project: dict[str, list[Any]] | None = None,
    excel_waveform_exports_enabled: bool = True,
    rms_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    rms_catalog_context_by_project: Mapping[str, Any] | None = None,
    resonance_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    sustained_sdpf_settings_by_project: Mapping[str, Mapping[str, object]] | None = None,
    envelope_dashboard_csv_enabled_by_project: Mapping[str, bool] | None = None,
    pni_case_mode_enabled_by_project: Mapping[str, bool] | None = None,
    progress: ProgressFn | None = None,
) -> list[Path]:
    """Run the connected analysis path end to end for selected projects/scopes."""
    roots = list(project_roots)
    selected_scopes = list(scopes)
    selected_voltages = [str(voltage) for voltage in voltages]
    selected_events = [str(event) for event in events]
    reports: list[Path] = []

    # Each pipeline stage owns a 100-point slice.  This keeps the progress
    # range stable while envelope construction reports source-read/merge work.
    progress_total = len(roots) * 500
    progress_completed = 0
    if progress is not None:
        progress(0, progress_total, "Preparing analysis")

    def stage_progress(current: int, total: int, message: str) -> None:
        if progress is None:
            return
        fraction = 1.0 if total <= 0 else max(0.0, min(1.0, current / total))
        progress(
            progress_completed + int(round(fraction * 100)),
            progress_total,
            message,
        )

    for project_root in roots:
        root = Path(project_root).resolve()
        project_key = str(root)
        root_resonance_settings = (resonance_settings_by_project or {}).get(
            project_key,
            resonance_settings,
        )
        root_sustained_settings = (sustained_sdpf_settings_by_project or {}).get(
            project_key,
            sustained_sdpf_settings,
        )
        _log(log, f"Analysis started: {root.name}")

        _log(log, "Building voltage envelope workbooks.")
        build_voltage_envelopes(
            [root],
            selected_scopes,
            selected_voltages,
            envelope_workers=envelope_workers,
            envelope_time_step=envelope_time_step,
            envelope_time_end=envelope_time_end,
            envelope_fallback_frequency=envelope_fallback_frequency,
            envelope_chart_x_max_by_project=envelope_chart_x_max_by_project,
            envelope_chart_x_major_by_project=envelope_chart_x_major_by_project,
            envelope_chart_y_limits_by_voltage=envelope_chart_y_limits_by_voltage,
            envelope_chart_show_sa_label=envelope_chart_show_sa_label,
            envelope_chart_move_labels=envelope_chart_move_labels,
            envelope_chart_top_left_cell=envelope_chart_top_left_cell,
            envelope_chart_width=envelope_chart_width,
            envelope_chart_height=envelope_chart_height,
            high_voltage_limit_factor=high_voltage_limit_factor,
            nonconv_cb_iip_limit=nonconv_cb_iip_limit,
            nonconv_cb_iir_limit=nonconv_cb_iir_limit,
            event_times=event_times,
            project_timing_by_project=project_timing_by_project,
            voltage_um_overrides_by_project=voltage_um_overrides_by_project,
            exclusions_by_project=exclusions_by_project,
            high_voltage_proposals_by_project=high_voltage_proposals_by_project,
            high_voltage_include_overrides_by_project=(
                high_voltage_include_overrides_by_project
            ),
            resonance_settings=root_resonance_settings,
            sustained_sdpf_settings=root_sustained_settings,
            sustained_sdpf_limit_overrides_by_project=sustained_sdpf_limit_overrides_by_project,
            voltage_configs_by_project=voltage_configs_by_project,
            sustained_sdpf_limits_by_project=sustained_sdpf_limits_by_project,
            nonconv_cases_by_project=nonconv_cases_by_project,
            envelope_dashboard_csv_enabled_by_project=(
                envelope_dashboard_csv_enabled_by_project
            ),
            pni_case_mode_enabled_by_project=pni_case_mode_enabled_by_project,
            log=log,
            check_cancel=check_cancel,
            progress=stage_progress,
        )
        progress_completed += 100
        if progress is not None:
            progress(progress_completed, progress_total, f"Envelopes ready: {root.name}")

        data_started = time.perf_counter()
        _log(log, "Preparing analysis data for plot batches.")
        if progress is not None:
            progress(progress_completed, progress_total, f"Preparing analysis data: {root.name}")
        rms_catalog_context = (rms_catalog_context_by_project or {}).get(project_key)
        pni_case_mode = bool(
            (pni_case_mode_enabled_by_project or {}).get(project_key, False)
        )
        rms_selections: list[rms_analysis.RMSSelection] | None = None
        parsed_rms_settings = rms_analysis.normalize_rms_settings(
            (rms_settings_by_project or {}).get(project_key)
        )
        if (
            pni_case_mode
            or (parsed_rms_settings["enabled"] and parsed_rms_settings["elements"])
        ):
            if (
                rms_catalog_context is None
                or not rms_catalog_context.mm_results_are_current()
                or bool(rms_catalog_context.context.pni_case_mode) != pni_case_mode
            ):
                rms_started = time.perf_counter()
                rms_catalog_context = analysis_engine.load_plotter_catalog(
                    root,
                    log,
                    check_cancel,
                    pni_case_mode=pni_case_mode,
                )
                _log(log, f"RMS catalog preparation finished: {time.perf_counter() - rms_started:.1f}s")
            rms_selections = rms_analysis.select_rms_rows_from_catalog(
                rms_catalog_context.catalog,
                parsed_rms_settings,
                selected_voltages,
                run_index=rms_catalog_context.run_index,
                frequency_hz=(
                    (project_timing_by_project or {}).get(project_key, {}).get("frequency")
                    or load_project_frequency(root)
                ),
                check_cancel=check_cancel,
                log=log,
            )

        sustained_payloads_by_scope: dict[str, Mapping[str, Any]] = {}
        sustained_cache_validations_by_scope: dict[
            str, sustained_sdpf.SustainedSDPFCacheValidation
        ] = {}
        parsed_sustained_settings = sustained_sdpf.SustainedSDPFSettings.from_mapping(
            root_sustained_settings
        )
        if parsed_sustained_settings.enabled:
            sustained_started = time.perf_counter()
            sustained_payloads_by_scope = {
                scope.folder: sustained_sdpf.load_results(root, scope.folder)
                for scope in selected_scopes
            }
            sustained_cache_validations_by_scope = {
                scope.folder: sustained_sdpf.validate_result_cache(
                    sustained_payloads_by_scope.get(scope.folder),
                    root,
                    parsed_sustained_settings,
                )
                for scope in selected_scopes
            }
            _log(
                log,
                f"Sustained result loading/validation finished: {time.perf_counter() - sustained_started:.1f}s",
            )
        _log(log, f"Analysis data preparation finished: {time.perf_counter() - data_started:.1f}s")
        progress_completed += 100
        if progress is not None:
            progress(
                progress_completed,
                progress_total,
                f"Analysis data ready: {root.name}",
            )

        _log(log, "Creating plot batch workbooks.")
        create_plot_batches(
            [root],
            selected_scopes,
            selected_voltages,
            selected_events,
            event_times=event_times,
            resonance_settings=root_resonance_settings,
            sustained_sdpf_settings=root_sustained_settings,
            sustained_sdpf_heatmap_settings_by_project=sustained_sdpf_heatmap_settings_by_project,
            sustained_sdpf_ranking_settings_by_project=sustained_sdpf_ranking_settings_by_project,
            excel_waveform_exports_enabled=excel_waveform_exports_enabled,
            sustained_payloads_by_scope=sustained_payloads_by_scope,
            sustained_cache_validations_by_scope=sustained_cache_validations_by_scope,
            rms_settings_by_project=rms_settings_by_project,
            rms_catalog_context_by_project=(
                {project_key: rms_catalog_context}
                if rms_catalog_context is not None
                else None
            ),
            pni_case_mode_enabled_by_project={project_key: pni_case_mode},
            rms_selections_by_project=(
                {project_key: rms_selections}
                if rms_selections is not None
                else None
            ),
            log=log,
            check_cancel=check_cancel,
            progress=stage_progress,
        )
        progress_completed += 100
        if progress is not None:
            progress(progress_completed, progress_total, f"Plot batches ready: {root.name}")

        _log(log, "Rendering plots from batch workbooks.")
        render_plot_batches(
            [root],
            selected_scopes,
            selected_events,
            resonance_settings=root_resonance_settings,
            sustained_sdpf_settings=root_sustained_settings,
            sustained_sdpf_heatmap_settings_by_project=sustained_sdpf_heatmap_settings_by_project,
            sustained_sdpf_ranking_settings_by_project=sustained_sdpf_ranking_settings_by_project,
            event_times=event_times,
            sustained_sdpf_limit_overrides_by_project=sustained_sdpf_limit_overrides_by_project,
            sustained_payloads_by_scope=sustained_payloads_by_scope,
            sustained_cache_validations_by_scope=sustained_cache_validations_by_scope,
            sustained_voltage_keys=selected_voltages,
            excel_waveform_exports_enabled=excel_waveform_exports_enabled,
            rms_settings_by_project=rms_settings_by_project,
            rms_catalog_context_by_project=(
                {project_key: rms_catalog_context}
                if rms_catalog_context is not None
                else None
            ),
            pni_case_mode_enabled_by_project={project_key: pni_case_mode},
            log=log,
            check_cancel=check_cancel,
            progress=stage_progress,
        )
        progress_completed += 100
        if progress is not None:
            progress(progress_completed, progress_total, f"Plots rendered: {root.name}")

        _log(log, "Building reports from generated plots and selected dashboard figures.")
        if progress is not None:
            progress(progress_completed, progress_total, f"Building reports: {root.name}")
        reports.extend(
            build_reports_from_existing_plots(
                [root],
                selected_scopes,
                selected_voltages,
                selected_events,
                dashboard_figure_ids_by_project=dashboard_figure_ids_by_project,
                resonance_settings=root_resonance_settings,
                sustained_sdpf_settings=root_sustained_settings,
                sustained_sdpf_heatmap_settings_by_project=sustained_sdpf_heatmap_settings_by_project,
                sustained_sdpf_ranking_settings_by_project=sustained_sdpf_ranking_settings_by_project,
                render_heatmaps=False,
                sustained_payloads_by_project_scope={
                    str(root): sustained_payloads_by_scope,
                },
                sustained_cache_validations_by_project_scope={
                    str(root): sustained_cache_validations_by_scope,
                },
                event_times=event_times,
                rms_settings_by_project=rms_settings_by_project,
                rms_selections_by_project=(
                    {project_key: rms_selections}
                    if rms_selections is not None
                    else None
                ),
                pni_case_mode_enabled_by_project={project_key: pni_case_mode},
                log=log,
                check_cancel=check_cancel,
            )
        )
        _log(log, f"Analysis complete: {root.name}")
        progress_completed += 100
        if progress is not None:
            progress(progress_completed, progress_total, f"Reports ready: {root.name}")

    return reports
