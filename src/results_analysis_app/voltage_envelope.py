from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, field, fields, is_dataclass, replace
import csv
import gzip
import hashlib
import io
import json
import re
import shutil
import tempfile
import warnings
from pathlib import Path
from typing import Any
import math
import os
import threading
import time

import numpy as np
import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from results_analysis_app import (
    envelope_data_cache,
    resonance_checks,
    storage,
    sustained_sdpf,
    sustained_sdpf_heatmap,
)
from results_analysis_app.common import (
    CancelFn,
    LogFn,
    ProgressFn,
    check_cancel as _cancel,
    log_message as _log,
)
from results_analysis_app.envelope_chart import create_combined_envelope_plot, create_resonance_check_charts
from results_analysis_app.excel import autofit_workbook, excel_app
from results_analysis_app.exclusions import ExclusionMatcher, ExclusionRule
from results_analysis_app.models import (
    DEFAULT_ENVELOPE_CHART_HEIGHT,
    DEFAULT_ENVELOPE_CHART_WIDTH,
    DEFAULT_ENVELOPE_FALLBACK_FREQUENCY,
    DEFAULT_ENVELOPE_WORKERS,
    DEFAULT_ENVELOPE_TIME_END,
    DEFAULT_ENVELOPE_TIME_STEP,
    MAX_ENVELOPE_WORKERS,
    DEFAULT_HIGH_VOLTAGE_LIMIT_FACTOR,
    DEFAULT_NONCONV_CB_IIP_LIMIT,
    DEFAULT_NONCONV_CB_IIR_LIMIT,
    ScopeEntry,
    automatic_worker_count,
    detected_logical_cpu_count,
    normalize_positive_float,
)
from results_analysis_app.project_config import (
    ProjectTiming,
    input_data_workbook,
    load_project_timing,
    load_voltage_configs,
    normalize_voltage,
)
from pscad_plotter_app_v3.services.waveform_io import (
    InfDescriptor,
    hash_inf_file,
    load_out_columns,
    out_file_for_pgb,
    parse_inf_descriptors,
)
from pscad_plotter_app_v3.services.project_conventions import (
    case_run_from_inf_path,
    normalize_fault_label,
    pni_case_name_from_path,
)


FrequencyFallbackFn = Callable[[str], None]
OutFileData = tuple[np.ndarray, dict[int, np.ndarray]]
SUSTAINED_ENTRY = envelope_data_cache.SUSTAINED_ENTRY

FREQUENCY_FALLBACK_MESSAGE_PREFIX = "FREQUENCY_FALLBACK|"
HIGH_VOLTAGE_LIMIT_FACTOR = DEFAULT_HIGH_VOLTAGE_LIMIT_FACTOR
NONCONV_CB_IIP_LIMIT = DEFAULT_NONCONV_CB_IIP_LIMIT
NONCONV_CB_IIR_LIMIT = DEFAULT_NONCONV_CB_IIR_LIMIT
TIME_STEP = DEFAULT_ENVELOPE_TIME_STEP
TIME_END = DEFAULT_ENVELOPE_TIME_END
MAX_WORKERS_ENV = "RESULTS_ANALYSIS_ENVELOPE_WORKERS"
# Statistic files are small in the normal case, so process-pool startup is
# only worthwhile for a large project.  Keep this parser pool separate from
# the raw waveform pool; the latter is intentionally sized for waveform work.
STATISTIC_POOL_THRESHOLD = 1000
MAX_STATISTIC_WORKERS = 4
_STATISTIC_OUTPUT_SEPARATOR = re.compile(r" +Output+ ")
_STATISTIC_INTEGER_TOKEN = re.compile(r"[+-]?\d+$")
# Legacy envelope manifests and per-run pickle caches are removed as part of
# the next envelope build; the current derived run-data cache is separate.
LEGACY_ENVELOPE_MANIFEST_FILENAME = ".envelope_manifest.json"
ENVELOPE_MANIFEST_VERSION = 3
# Bump with run-data precision changes so prior envelope outputs rebuild once.
ENVELOPE_CALCULATION_VERSION = 2
ENVELOPE_PRESENTATION_VERSION = 1
# RunEnvelopePeaks follows the fixed ranked-grid contract from its exporter.
RUN_ENVELOPE_PEAK_STEP_SECONDS = 0.002
RUN_ENVELOPE_PEAK_SFO_INDEX = 2
RUN_ENVELOPE_PEAK_TOV_INDEX = 10
RUN_ENVELOPE_PEAK_FILENAME = "RunEnvelopePeaks.csv.gz"
RUN_ENVELOPE_PEAK_FRAGMENT = "RunEnvelopePeaks"
MANAGED_RUN_ENVELOPE_PEAKS_KEY = "managed_run_envelope_peak_outputs"

ENVELOPE_HEADERS = [
    "Time (s)",
    "Max_A", "Max_B", "Max_C",
    "Case_A", "Case_B", "Case_C",
    "Run_A", "Run_B", "Run_C",
    "Fault_type_A", "Fault_type_B", "Fault_type_C",
    "MM_name_A", "MM_name_B", "MM_name_C",
    "Max_all", "Case_all", "Run_all", "Fault_type_all", "MM_name_all",
]
DASHBOARD_ENVELOPE_HEADERS = [
    "Time (s)",
    "Max_A", "Max_B", "Max_C",
    "MM_name_A", "MM_name_B", "MM_name_C",
    "Max_all", "Case", "Run", "Fault_type", "MM_name_all",
]
DASHBOARD_PEAK_HEADERS = [
    "Case",
    "Run",
    "Fault_type",
    "MM_ID",
    "LG_SFO_kV_peak",
    "LG_TOV_kV_peak",
    "LL_SFO_kV_peak",
    "LL_TOV_kV_peak",
]
NONCONV_COLUMNS = ["Case", "Run", "Fault_type", "Source", "Signal", "Reason", "Value", "File"]
HIGH_VOLTAGE_COLUMNS = ["Case", "Run", "Fault_type", "MM_name", "Measurement", "Signal", "File", "Excluded_values", "Max_abs", "Limit"]


def _sustained_cache_versions(
    settings: sustained_sdpf.SustainedSDPFSettings | None,
) -> dict[str, int]:
    if settings is None or not settings.enabled:
        return {}
    return {
        "sustained_sdpf_result_version": sustained_sdpf.RESULT_VERSION,
        "sustained_sdpf_summary_version": sustained_sdpf.SUMMARY_WORKBOOK_VERSION,
    }


def _cache_json_value(value: Any) -> Any:
    if isinstance(value, pd.DataFrame):
        return _cache_json_value(value.to_dict("records"))
    if is_dataclass(value) and not isinstance(value, type):
        return {
            item.name: _cache_json_value(getattr(value, item.name))
            for item in fields(value)
        }
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        return {str(key): _cache_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_cache_json_value(item) for item in value]
    if isinstance(value, np.generic):
        return _cache_json_value(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _cache_signature(value: Any) -> str:
    encoded = json.dumps(
        _cache_json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.blake2b(encoded, digest_size=16).hexdigest()


def _run_data_cache_key(project_root: Path, voltage_key: str, inf_path: Path) -> str:
    return f"{voltage_key}\0{_relative_project_path(project_root, inf_path)}"


def _run_data_cache_signature(
    voltage_key: str,
    bus_prefix: str,
    bus_um: float,
    high_voltage_limit_factor: float,
    time_step: float,
    time_end: float,
    fallback_frequency: float,
    sustained_settings: sustained_sdpf.SustainedSDPFSettings,
    sustained_limits: sustained_sdpf.SDPFVoltageLimits | None,
    sustained_frequency: float,
    pni_case_mode: bool = False,
) -> str:
    return _cache_signature(
        {
            "version": envelope_data_cache.CACHE_VERSION,
            "envelope_calculation_version": ENVELOPE_CALCULATION_VERSION,
            "voltage": voltage_key,
            "pni_case_mode": bool(pni_case_mode),
            "bus_prefix": bus_prefix,
            "bus_um": bus_um,
            "high_voltage_limit_factor": high_voltage_limit_factor,
            "time_step": time_step,
            "time_end": time_end,
            "fallback_frequency": fallback_frequency,
            "sustained": sustained_settings,
            "sustained_limits": sustained_limits,
            "sustained_frequency": sustained_frequency,
            "sustained_result_version": sustained_sdpf.RESULT_VERSION,
        }
    )


def _relative_project_path(project_root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(project_root.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path.resolve())


def _file_manifest_entry(project_root: Path, path: Path) -> dict[str, Any]:
    relative = _relative_project_path(project_root, path)
    try:
        stat = path.stat()
    except OSError:
        return {"path": relative, "missing": True}
    return {
        "path": relative,
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


@dataclass(slots=True)
class _SourceFileInventory:
    """One directory listing shared by the envelope cache fingerprints."""

    records: dict[str, dict[str, Any]]
    paths_by_directory: dict[str, tuple[Path, ...]]
    output_paths_by_directory: dict[str, tuple[Path, ...]] = field(default_factory=dict)
    output_names_by_directory: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @staticmethod
    def _key(path: Path) -> str:
        try:
            return str(path.resolve(strict=False)).casefold()
        except (OSError, RuntimeError):
            return str(path).casefold()

    @staticmethod
    def _direct_key(path: Path) -> str:
        """Return a normalized absolute key without resolving the filesystem path."""
        return os.path.normcase(os.path.abspath(os.fspath(path))).casefold()

    def record(self, path: Path, project_root: Path) -> dict[str, Any]:
        record = self.records.get(self._direct_key(path))
        if record is None:
            # Keep the resolved lookup for inventories constructed with the
            # former canonical-key shape; ordinary hits use the direct key.
            record = self.records.get(self._key(path))
        if record is not None:
            return dict(record)
        return _file_manifest_entry(project_root, path)

    def directory_paths(self, directory: Path) -> tuple[Path, ...]:
        paths = self.paths_by_directory.get(self._direct_key(directory))
        if paths is not None:
            return paths
        return self.paths_by_directory.get(self._key(directory), ())

    def output_paths(self, directory: Path, stem: str) -> tuple[Path, ...]:
        """Return output files whose names start with an `.inf` stem.

        Output names are sorted once during inventory construction.  A binary
        search narrows the candidate range, avoiding a full directory scan for
        every `.inf` manifest while preserving the former prefix rule.
        """
        key = self._direct_key(directory)
        names = self.output_names_by_directory.get(key)
        paths = self.output_paths_by_directory.get(key)
        if names is None or paths is None:
            key = self._key(directory)
            names = self.output_names_by_directory.get(key)
            paths = self.output_paths_by_directory.get(key)
        if names is None or paths is None:
            # Keep inventories constructed with the old two-field shape
            # correct; new inventories always take the indexed path above.
            folded_stem = stem.casefold()
            return tuple(
                path
                for path in self.directory_paths(directory)
                if path.suffix.casefold() == ".out"
                and path.name.casefold().startswith(folded_stem)
            )
        folded_stem = stem.casefold()
        first = bisect_left(names, folded_stem)
        return tuple(
            path
            for name, path in zip(names[first:], paths[first:])
            if name.startswith(folded_stem)
        )


def _source_file_inventory(
    project_root: Path,
    inf_paths: Iterable[Path],
    extra_paths: Iterable[Path] = (),
) -> _SourceFileInventory:
    """Collect source file metadata with one scan per input directory.

    The envelope and Sustained manifests need the same small size/mtime
    records.  Building the directory index once avoids a separate glob/stat
    pass for every `.inf` file and every selected scope.
    """
    root = Path(project_root)
    root_resolved = root.resolve()
    directories = list(dict.fromkeys(Path(path).parent for path in inf_paths))
    records: dict[str, dict[str, Any]] = {}
    paths_by_directory: dict[str, tuple[Path, ...]] = {}
    output_paths_by_directory: dict[str, tuple[Path, ...]] = {}
    output_names_by_directory: dict[str, tuple[str, ...]] = {}

    def relative_path(path: Path) -> str:
        try:
            return path.relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            return str(path.resolve(strict=False))

    def add_path(path: Path, stat_result: os.stat_result | None = None) -> None:
        key = _SourceFileInventory._direct_key(path)
        if key in records:
            return
        if stat_result is None:
            try:
                stat_result = path.stat()
            except OSError:
                records[key] = {"path": relative_path(path), "missing": True}
                return
        records[key] = {
            "path": relative_path(path),
            "size": int(stat_result.st_size),
            "mtime_ns": int(stat_result.st_mtime_ns),
        }

    for directory in directories:
        found: list[Path] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    suffix = Path(entry.name).suffix.casefold()
                    if suffix not in {".inf", ".out"}:
                        continue
                    path = directory / entry.name
                    found.append(path)
                    try:
                        add_path(path, entry.stat())
                    except OSError:
                        add_path(path)
        except OSError:
            pass
        directory_key = _SourceFileInventory._direct_key(directory)
        sorted_found = tuple(sorted(found, key=lambda path: path.name.casefold()))
        paths_by_directory[directory_key] = sorted_found
        outputs = tuple(path for path in sorted_found if path.suffix.casefold() == ".out")
        output_paths_by_directory[directory_key] = outputs
        output_names_by_directory[directory_key] = tuple(
            path.name.casefold() for path in outputs
        )

    for path in extra_paths:
        add_path(Path(path))
    return _SourceFileInventory(
        records,
        paths_by_directory,
        output_paths_by_directory,
        output_names_by_directory,
    )


def _remove_legacy_envelope_cache(project_root: Path) -> None:
    output_root = project_root / "Voltage_envelope"
    try:
        (output_root / LEGACY_ENVELOPE_MANIFEST_FILENAME).unlink(missing_ok=True)
    except OSError:
        pass
    shutil.rmtree(output_root / ".run_cache", ignore_errors=True)


def _run_source_manifest(
    project_root: Path,
    inf_path: Path,
    source_inventory: _SourceFileInventory | None = None,
) -> list[dict[str, Any]]:
    candidates = [inf_path]
    if source_inventory is None:
        try:
            candidates.extend(sorted(inf_path.parent.glob(f"{inf_path.stem}*.out")))
        except OSError:
            pass
        return [_file_manifest_entry(project_root, path) for path in dict.fromkeys(candidates)]

    stem = inf_path.stem.casefold()
    candidates.extend(source_inventory.output_paths(inf_path.parent, stem))
    return [
        source_inventory.record(path, project_root)
        for path in dict.fromkeys(candidates)
    ]


def _run_source_manifests(
    project_root: Path,
    inf_paths: Iterable[Path],
    source_inventory: _SourceFileInventory | None = None,
) -> dict[Path, list[dict[str, Any]]]:
    return {
        path: _run_source_manifest(project_root, path, source_inventory)
        for path in sorted(set(inf_paths))
    }


def _validated_envelope_manifest(
    project_root: Path,
    calculation_signature: str,
    *,
    validate_run_peak_output: bool = True,
) -> tuple[dict[str, Any], dict[str, Path]] | None:
    cache = storage.load_project_analysis_cache(project_root)
    payload = cache.get("envelope")
    if not isinstance(payload, dict) or payload.get("version") != ENVELOPE_MANIFEST_VERSION:
        return None
    stored_signature = payload.get("calculation_signature", payload.get("signature"))
    if stored_signature != calculation_signature:
        return None
    output_records = payload.get("outputs")
    calculation_records = payload.get("calculation_outputs", output_records)
    if not isinstance(output_records, list) or not isinstance(calculation_records, list):
        return None
    outputs_by_record: dict[str, Path] = {}
    for record in calculation_records:
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            return None
        if (
            not validate_run_peak_output
            and Path(record["path"]).name == RUN_ENVELOPE_PEAK_FILENAME
        ):
            continue
        path = project_root / Path(record["path"])
        if _file_manifest_entry(project_root, path) != record:
            return None
        outputs_by_record[record["path"]] = path
    for record in output_records:
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            return None
        if (
            not validate_run_peak_output
            and Path(record["path"]).name == RUN_ENVELOPE_PEAK_FILENAME
        ):
            continue
        if record["path"] in outputs_by_record:
            continue
        path = project_root / Path(record["path"])
        if path.is_file() and _file_manifest_entry(project_root, path) == record:
            outputs_by_record[record["path"]] = path
    return payload, outputs_by_record


def _envelope_manifest_payload(
    project_root: Path,
    calculation_signature: str,
    *,
    validate_run_peak_output: bool = True,
) -> dict[str, Any] | None:
    validated = _validated_envelope_manifest(
        project_root,
        calculation_signature,
        validate_run_peak_output=validate_run_peak_output,
    )
    return validated[0] if validated is not None else None


def _envelope_manifest_matches(
    project_root: Path,
    signature: str,
    *,
    validate_run_peak_output: bool = True,
) -> list[Path] | None:
    validated = _validated_envelope_manifest(
        project_root,
        signature,
        validate_run_peak_output=validate_run_peak_output,
    )
    if validated is None:
        return None
    payload, outputs_by_record = validated

    if validate_run_peak_output:
        artifacts = payload.get("artifacts")
        dashboard_paths = (
            artifacts.get("dashboard_csv_outputs")
            if isinstance(artifacts, dict)
            else None
        )
        if dashboard_paths:
            if not isinstance(dashboard_paths, list):
                return None
            peak_status_by_scope = artifacts.get(
                "run_envelope_peaks_status_by_scope"
            )
            if not isinstance(peak_status_by_scope, dict):
                return None
            dashboard_scopes = {
                Path(path).parent.name
                for path in dashboard_paths
                if isinstance(path, str)
                and Path(path).name in {
                    "LGp.csv",
                    "LLp.csv",
                    RUN_ENVELOPE_PEAK_FILENAME,
                }
            }
            peak_scopes = {
                Path(path).parent.name
                for path in dashboard_paths
                if isinstance(path, str)
                and Path(path).name == RUN_ENVELOPE_PEAK_FILENAME
            }
            if set(peak_status_by_scope) != dashboard_scopes:
                return None
            for scope_folder, peak_status in peak_status_by_scope.items():
                if peak_status not in {
                    "written",
                    "no_eligible_peaks",
                    "unsupported_grid",
                    "preserved_unmanaged",
                }:
                    return None
                if (peak_status == "written") != (scope_folder in peak_scopes):
                    return None
                if peak_status == "preserved_unmanaged":
                    if scope_folder in peak_scopes:
                        return None
                    peak_path = (
                        project_root
                        / "Dashboards"
                        / "Envelope"
                        / str(scope_folder)
                        / RUN_ENVELOPE_PEAK_FILENAME
                    )
                    if not peak_path.exists():
                        return None

    return_records = payload.get("return_outputs", payload.get("outputs", []))
    if not isinstance(return_records, list):
        return None
    outputs: list[Path] = []
    for record in return_records:
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            return None
        path = outputs_by_record.get(record["path"])
        if path is None or record != _file_manifest_entry(project_root, path):
            return None
        outputs.append(path)
    return outputs


def _write_envelope_manifest(
    project_root: Path,
    signature: str,
    outputs: Iterable[Path],
    return_outputs: Iterable[Path] | None = None,
    *,
    presentation_signature: str | None = None,
    artifacts: dict[str, Any] | None = None,
    calculation_outputs: Iterable[Path] | None = None,
    presentation_outputs: Iterable[Path] | None = None,
) -> None:
    output_paths = list(dict.fromkeys(Path(output) for output in outputs))
    return_paths = list(
        dict.fromkeys(
            Path(output)
            for output in (return_outputs if return_outputs is not None else output_paths)
        )
    )
    records = [
        _file_manifest_entry(project_root, path)
        for path in output_paths
        if path.is_file()
    ]
    return_records = [
        _file_manifest_entry(project_root, path)
        for path in return_paths
        if path.is_file()
    ]
    calculation_paths = list(
        dict.fromkeys(
            Path(output)
            for output in (calculation_outputs if calculation_outputs is not None else output_paths)
        )
    )
    calculation_records = [
        _file_manifest_entry(project_root, path)
        for path in calculation_paths
        if path.is_file()
    ]
    presentation_paths = list(
        dict.fromkeys(
            Path(output)
            for output in (presentation_outputs if presentation_outputs is not None else ())
        )
    )
    presentation_records = [
        _file_manifest_entry(project_root, path)
        for path in presentation_paths
        if path.is_file()
    ]
    cache = storage.load_project_analysis_cache(project_root)
    prior_envelope = cache.get("envelope")
    managed_peak_outputs = (
        dict(prior_envelope.get(MANAGED_RUN_ENVELOPE_PEAKS_KEY, {}))
        if isinstance(prior_envelope, dict)
        and isinstance(prior_envelope.get(MANAGED_RUN_ENVELOPE_PEAKS_KEY), dict)
        else {}
    )
    if isinstance(artifacts, dict):
        dashboard_paths = artifacts.get("dashboard_csv_outputs", [])
        if isinstance(dashboard_paths, list):
            for raw_path in dashboard_paths:
                if not isinstance(raw_path, str) or Path(raw_path).name != RUN_ENVELOPE_PEAK_FILENAME:
                    continue
                path = Path(project_root) / Path(raw_path)
                record = _file_manifest_entry(project_root, path)
                if not record.get("missing"):
                    managed_peak_outputs[raw_path] = record
    envelope_cache: dict[str, Any] = {
        "version": ENVELOPE_MANIFEST_VERSION,
        "signature": signature,
        "calculation_signature": signature,
        "outputs": sorted(records, key=lambda item: str(item["path"]).casefold()),
        "calculation_outputs": sorted(
            calculation_records,
            key=lambda item: str(item["path"]).casefold(),
        ),
        "presentation_outputs": sorted(
            presentation_records,
            key=lambda item: str(item["path"]).casefold(),
        ),
        "return_outputs": sorted(
            return_records,
            key=lambda item: str(item["path"]).casefold(),
        ),
        MANAGED_RUN_ENVELOPE_PEAKS_KEY: managed_peak_outputs,
    }
    if presentation_signature is not None:
        envelope_cache["presentation_signature"] = presentation_signature
    if artifacts is not None:
        envelope_cache["artifacts"] = artifacts
    cache["envelope"] = envelope_cache
    storage.save_project_analysis_cache(project_root, cache)


def _refresh_cached_presentation(
    project_root: Path,
    payload: dict[str, Any] | None,
    voltage_keys: list[str],
    scopes: list[ScopeEntry],
    chart_axis_limits: dict[str, float | None],
    chart_axis_limits_by_voltage: dict[str, dict[str, float | None]] | None,
    event_times: dict[str, float] | None,
    show_sa_label: bool,
    move_labels: bool,
    chart_top_left_cell: str | None,
    chart_size: dict[str, float],
    build_charts: bool,
    dashboard_csvs_enabled: bool,
    dashboard_peak_grid_supported: bool,
    log: LogFn | None,
    check_cancel: CancelFn | None,
    calculation_signature: str,
    presentation_signature: str,
) -> list[Path] | None:
    """Refresh chart/display artifacts while retaining valid calculations."""
    if not isinstance(payload, dict):
        return None
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict):
        return None
    stored_peak_status_by_scope = artifacts.get(
        "run_envelope_peaks_status_by_scope"
    )

    def artifact_paths(key: str) -> list[Path] | None:
        raw_paths = artifacts.get(key, [])
        if not isinstance(raw_paths, list):
            return None
        paths: list[Path] = []
        for raw_path in raw_paths:
            if not isinstance(raw_path, str):
                return None
            path = project_root / Path(raw_path)
            if not path.is_file():
                return None
            paths.append(path)
        return paths

    result_outputs = artifact_paths("result_outputs")
    data_outputs = artifact_paths("data_outputs")
    resonance_workbooks = artifact_paths("resonance_workbooks")
    sustained_summary_outputs = artifact_paths("sustained_summary_outputs")
    dashboard_csv_outputs = (
        artifact_paths("dashboard_csv_outputs") if dashboard_csvs_enabled else []
    )
    raw_chart_inputs = artifacts.get("chart_inputs", [])
    if None in (
        result_outputs,
        data_outputs,
        resonance_workbooks,
        sustained_summary_outputs,
    ):
        return None
    if dashboard_csvs_enabled and dashboard_csv_outputs is None:
        return None
    if dashboard_csvs_enabled and scopes and not dashboard_csv_outputs:
        return None
    if dashboard_csvs_enabled:
        peak_status_by_scope = artifacts.get(
            "run_envelope_peaks_status_by_scope"
        )
        if not isinstance(peak_status_by_scope, dict):
            return None
        expected_dashboard_paths: set[Path] = set()
        for scope in scopes:
            peak_status = peak_status_by_scope.get(scope.folder)
            if dashboard_peak_grid_supported:
                if peak_status not in {
                    "written",
                    "no_eligible_peaks",
                    "preserved_unmanaged",
                }:
                    return None
            elif peak_status not in {"unsupported_grid", "preserved_unmanaged"}:
                return None
            scope_dir = project_root / "Dashboards" / "Envelope" / scope.folder
            expected_dashboard_paths.update(
                {scope_dir / "LGp.csv", scope_dir / "LLp.csv"}
            )
            if peak_status == "written":
                expected_dashboard_paths.add(
                    scope_dir / RUN_ENVELOPE_PEAK_FILENAME
                )
            elif peak_status == "preserved_unmanaged" and not (
                scope_dir / RUN_ENVELOPE_PEAK_FILENAME
            ).exists():
                return None
        if set(dashboard_csv_outputs or []) != expected_dashboard_paths:
            return None
        raw_calculation_records = payload.get(
            "calculation_outputs", payload.get("outputs", [])
        )
        if not isinstance(raw_calculation_records, list):
            return None
        calculation_records = {
            str(record.get("path")): record
            for record in raw_calculation_records
            if isinstance(record, dict) and isinstance(record.get("path"), str)
        }
        for path in expected_dashboard_paths:
            record = calculation_records.get(_relative_project_path(project_root, path))
            if record is None or record != _file_manifest_entry(project_root, path):
                return None
    if not isinstance(raw_chart_inputs, list):
        return None
    chart_inputs: list[tuple[str, Path, Path]] = []
    for item in raw_chart_inputs:
        if not isinstance(item, dict):
            return None
        voltage = str(item.get("voltage", ""))
        envelope_raw = item.get("envelope")
        combined_raw = item.get("combined")
        if not isinstance(envelope_raw, str) or not isinstance(combined_raw, str):
            return None
        envelope_path = project_root / Path(envelope_raw)
        combined_path = project_root / Path(combined_raw)
        if not envelope_path.is_file():
            return None
        chart_inputs.append((voltage, envelope_path, combined_path))

    outputs = list(result_outputs or [])
    chart_outputs: list[Path] = []
    if build_charts:
        with ExitStack() as stack:
            excel = stack.enter_context(excel_app()) if data_outputs or chart_inputs or resonance_workbooks else None
            for workbook_path in data_outputs or []:
                _cancel(check_cancel)
                autofit_workbook(excel, workbook_path)
            outputs.extend(sustained_summary_outputs or [])
            for voltage_key, envelope_path, combined_path in chart_inputs:
                if voltage_key not in voltage_keys:
                    continue
                _cancel(check_cancel)
                chart_outputs.append(
                    create_combined_envelope_plot(
                        envelope_path,
                        combined_path,
                        excel,
                        axis_limits_override=chart_axis_limits,
                        axis_limits_by_voltage=chart_axis_limits_by_voltage,
                        event_times=event_times,
                        show_sa_label=show_sa_label,
                        move_labels=move_labels,
                        chart_top_left_cell=chart_top_left_cell,
                        chart_size=chart_size,
                    )
                )
            for workbook_path in resonance_workbooks or []:
                _cancel(check_cancel)
                create_resonance_check_charts(
                    workbook_path,
                    excel,
                    x_max=chart_axis_limits["x_max"],
                    x_major=chart_axis_limits["x_major"],
                )
        outputs.extend(chart_outputs)
    else:
        if data_outputs:
            with excel_app() as excel:
                for workbook_path in data_outputs:
                    _cancel(check_cancel)
                    autofit_workbook(excel, workbook_path)
        outputs.extend(data_outputs or [])
        outputs.extend(resonance_workbooks or [])

    manifest_outputs = [
        *outputs,
        *(data_outputs or []),
        *(resonance_workbooks or []),
        *(sustained_summary_outputs or []),
        *(dashboard_csv_outputs or []),
        *chart_outputs,
    ]
    artifacts = {
        "result_outputs": [
            _relative_project_path(project_root, path) for path in result_outputs or []
        ],
        "data_outputs": [
            _relative_project_path(project_root, path) for path in data_outputs or []
        ],
        "sustained_summary_outputs": [
            _relative_project_path(project_root, path)
            for path in sustained_summary_outputs or []
        ],
        "dashboard_csv_outputs": [
            _relative_project_path(project_root, path)
            for path in dashboard_csv_outputs or []
        ],
        "resonance_workbooks": [
            _relative_project_path(project_root, path)
            for path in resonance_workbooks or []
        ],
        "chart_inputs": [
            {
                "voltage": voltage,
                "envelope": _relative_project_path(project_root, envelope_path),
                "combined": _relative_project_path(project_root, combined_path),
            }
            for voltage, envelope_path, combined_path in chart_inputs
        ],
    }
    if dashboard_csvs_enabled:
        artifacts["run_envelope_peaks_status_by_scope"] = (
            stored_peak_status_by_scope
        )
    _write_envelope_manifest(
        project_root,
        calculation_signature,
        manifest_outputs,
        return_outputs=outputs,
        presentation_signature=presentation_signature,
        artifacts=artifacts,
        calculation_outputs=[
            *(result_outputs or []),
            *(data_outputs or []),
            *(resonance_workbooks or []),
            *(dashboard_csv_outputs or []),
        ],
        presentation_outputs=chart_outputs,
    )
    _log(log, f"Reused envelope calculations; refreshed presentation: {project_root.name}")
    return outputs


@dataclass
class _VoltageBuildResult:
    chart_inputs: list[tuple[str, Path, Path]]
    resonance_results: list[resonance_checks.ResonanceResult]
    data_outputs: list[Path]
    sustained_results: dict[tuple[str, str], sustained_sdpf.SustainedSDPFResult | None] = field(default_factory=dict)
    sustained_observations: dict[tuple[str, str], list[sustained_sdpf.SustainedSDPFResult]] = field(default_factory=dict)
    sustained_signature_inputs: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    cache_updates: dict[Path, envelope_data_cache.RunData] = field(default_factory=dict)
    dashboard_csv_fragments: list[tuple[str, str, Path, int]] = field(default_factory=list)


@dataclass
class _BusWaveforms:
    times: list[np.ndarray]
    values: list[np.ndarray]
    absolute_values: list[np.ndarray]
    signals: list[str]
    context: str


def build_voltage_envelopes(
    project_root: Path,
    scopes: Iterable[ScopeEntry],
    voltages: Iterable[str],
    log: LogFn | None = None,
    check_cancel: CancelFn | None = None,
    envelope_workers: int | None = None,
    exclusions: list[ExclusionRule] | None = None,
    high_voltage_proposals: list[dict[str, object]] | None = None,
    high_voltage_include_overrides: list[tuple[str, str, int, str]] | None = None,
    envelope_time_step: float | None = None,
    envelope_time_end: float | None = None,
    envelope_fallback_frequency: float | None = None,
    envelope_chart_x_max: float | None = None,
    envelope_chart_x_major: float | None = None,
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
    project_timing: ProjectTiming | None = None,
    voltage_um_overrides: dict[str, float] | None = None,
    resonance_settings: dict[str, Any] | None = None,
    build_charts: bool = True,
    sustained_sdpf_settings: dict[str, Any] | None = None,
    sustained_sdpf_limit_overrides: dict[str, dict[str, float]] | None = None,
    voltage_configs: dict[str, Any] | None = None,
    sustained_sdpf_limits_by_voltage: dict[str, sustained_sdpf.SDPFVoltageLimits] | None = None,
    nonconv_cases: Iterable[Any] | None = None,
    progress: ProgressFn | None = None,
    create_dashboard_csvs: bool = False,
    pni_case_mode: bool = False,
) -> list[Path]:
    started = time.perf_counter()
    project_root = Path(project_root)
    if progress is not None:
        progress(0, 100, f"Preparing envelopes: {project_root.name}")
    _remove_legacy_envelope_cache(project_root)
    case_root = project_root / "Case_folder"
    if not case_root.is_dir():
        raise FileNotFoundError(f"Case_folder not found: {case_root}")
    incremental_cache_enabled = storage.project_incremental_run_data_enabled(project_root)

    total_workers = _configured_worker_count(envelope_workers)
    _log(log, f"Reading statistic and convergence data: {project_root.name}")
    stat_started = time.perf_counter()
    df_stat = _read_stat_files(
        project_root,
        log=log,
        pni_case_mode=pni_case_mode,
    )
    cb_iip_limit = normalize_positive_float(nonconv_cb_iip_limit, NONCONV_CB_IIP_LIMIT)
    cb_iir_limit = normalize_positive_float(nonconv_cb_iir_limit, NONCONV_CB_IIR_LIMIT)
    nonconv_warnings: list[str] = []
    if nonconv_cases is None:
        df_nonconv = _find_non_convergent_cases(
            case_root,
            df_stat,
            cb_iip_limit,
            cb_iir_limit,
            warnings=nonconv_warnings,
            worker_count=total_workers,
            check_cancel=check_cancel,
            pni_case_mode=pni_case_mode,
        )
    else:
        df_nonconv = _nonconv_dataframe(nonconv_cases)
    for warning in nonconv_warnings:
        _log(log, warning)
    _log(log, f"Envelope setup complete: {project_root.name} | {_elapsed(stat_started)}")
    detected_nonconv_keys = _nonconv_keys(df_nonconv)
    exclusion_matcher = ExclusionMatcher(exclusions or [])
    include_override_keys = {
        key
        for voltage, case, run, bus in high_voltage_include_overrides or []
        if (key := _high_voltage_key(voltage, case, run, bus)) is not None
    }
    if detected_nonconv_keys:
        _log(log, f"Detected non-convergent proposals: {len(detected_nonconv_keys)}")
    if exclusion_matcher.rules:
        _log(log, f"Applied exclusion rules: {len(exclusion_matcher.rules)}")
    chart_axis_limits = _chart_axis_limits(envelope_chart_x_max, envelope_chart_x_major)
    limit_factor = normalize_positive_float(high_voltage_limit_factor, HIGH_VOLTAGE_LIMIT_FACTOR)
    time_step = normalize_positive_float(envelope_time_step, TIME_STEP)
    project_timing = project_timing or load_project_timing(project_root)
    automatic_time_end = envelope_time_end is None
    requested_time_end = (
        project_timing.final_duration or TIME_END
        if automatic_time_end
        else normalize_positive_float(envelope_time_end, TIME_END)
    )
    time_end = min(requested_time_end, project_timing.final_duration or requested_time_end)
    if project_timing.final_duration is not None:
        source = "Use project duration" if automatic_time_end else f"Settings limit {requested_time_end:g} s"
        _log(
            log,
            f"Envelope time end: {time_end:g} s "
            f"({source}; Input_Data Final duration {project_timing.final_duration:g} s)",
        )
    else:
        source = "automatic fallback" if automatic_time_end else "Settings"
        _log(log, f"Envelope time end from {source}: {time_end:g} s")
    resonance_settings_obj = resonance_checks.ResonanceSettings.from_mapping(resonance_settings)
    sustained_settings_obj = sustained_sdpf.SustainedSDPFSettings.from_mapping(sustained_sdpf_settings)
    sustained_worker_settings = sustained_settings_obj
    if resonance_settings_obj.enabled and not resonance_settings_obj.auto_release:
        if not (0.0 <= resonance_settings_obj.manual_analysis_start < time_end):
            raise ValueError("Manual analysis start time must be within [0, envelope time end).")
        if resonance_checks.NO_SETTLE_GROWTH in resonance_settings_obj.enabled_checks:
            _log(log, "No-settle growth skipped: manual analysis start time is enabled, so physical release detection is bypassed.")
    settings_fallback_frequency = normalize_positive_float(envelope_fallback_frequency, DEFAULT_ENVELOPE_FALLBACK_FREQUENCY)
    project_frequency = project_timing.frequency
    project_frequency_source = project_timing.frequency_source
    fallback_frequency = project_frequency or settings_fallback_frequency
    if project_frequency_source == "shared Settings fallback":
        _log(
            log,
            "Frequency selection: waveform auto-detection first; no project fallback "
            f"is available, so shared Settings fallback {fallback_frequency:g} Hz is next.",
        )
    elif project_frequency is not None:
        if project_frequency_source == "project Settings override":
            project_fallback_description = (
                f"manual project fallback {fallback_frequency:g} Hz from Settings"
            )
        elif project_frequency_source == "Input_Data!B16":
            project_fallback_description = (
                f"project fallback {fallback_frequency:g} Hz from Input_Data!B16"
            )
        else:
            project_fallback_description = f"configured project fallback {fallback_frequency:g} Hz"
        _log(
            log,
            "Frequency selection: waveform auto-detection first; if it fails, use "
            f"{project_fallback_description}.",
        )
    else:
        _log(
            log,
            f"Frequency selection: waveform auto-detection first; Input_Data!B16 is "
            f"unavailable, so shared Settings fallback {fallback_frequency:g} Hz applies "
            "if detection fails.",
        )
    frequency_warning_lock = threading.Lock()
    frequency_warning_sent = False

    def notify_frequency_fallback(context: str) -> None:
        nonlocal frequency_warning_sent
        with frequency_warning_lock:
            first_warning = not frequency_warning_sent
            frequency_warning_sent = True
        if project_frequency is not None:
            if project_frequency_source == "project Settings override":
                fallback_message = (
                    f"using manual project fallback {fallback_frequency:g} Hz from Settings"
                )
            elif project_frequency_source == "shared Settings fallback":
                fallback_message = (
                    f"using shared Settings fallback {fallback_frequency:g} Hz"
                )
            elif project_frequency_source == "Input_Data!B16":
                fallback_message = (
                    f"using project fallback {fallback_frequency:g} Hz from Input_Data!B16"
                )
            else:
                fallback_message = f"using configured project fallback {fallback_frequency:g} Hz"
            _log(
                log,
                f"Frequency auto-detection failed; {fallback_message}: {context}",
            )
            return
        if first_warning:
            _log(
                log,
                f"{FREQUENCY_FALLBACK_MESSAGE_PREFIX}{project_root.name}|{fallback_frequency:g}|{context}",
            )
        else:
            _log(
                log,
                f"Frequency auto-detection failed; using shared Settings fallback "
                f"{fallback_frequency:g} Hz: {context}",
            )

    chart_size = {
        "width": normalize_positive_float(envelope_chart_width, DEFAULT_ENVELOPE_CHART_WIDTH),
        "height": normalize_positive_float(envelope_chart_height, DEFAULT_ENVELOPE_CHART_HEIGHT),
    }
    if voltage_configs is None or voltage_um_overrides:
        voltage_configs = load_voltage_configs(project_root, um_overrides=voltage_um_overrides)
    else:
        voltage_configs = dict(voltage_configs)
    sustained_limits_by_voltage: dict[str, sustained_sdpf.SDPFVoltageLimits] = {}
    sustained_limit_warnings: list[str] = []
    if sustained_settings_obj.enabled:
        if sustained_sdpf_limits_by_voltage is None:
            sustained_limits_by_voltage, sustained_limit_warnings = sustained_sdpf.resolve_project_limits(
                project_root,
                workbook_path=input_data_workbook(project_root),
                overrides_path=project_root / "Plots" / ".plottool_v3" / "limits.json",
                manual_overrides=sustained_sdpf_limit_overrides,
            )
        else:
            sustained_limits_by_voltage = sustained_sdpf.apply_limit_overrides(
                sustained_sdpf_limits_by_voltage,
                sustained_sdpf_limit_overrides,
            )
        for warning in sustained_limit_warnings:
            _log(log, f"Sustained SDPF: {warning}")
    outputs: list[Path] = []
    sustained_summary_outputs: list[Path] = []

    selected_scopes = list(scopes)
    inf_inventory = _inf_inventory(
        case_root,
        exclusion_matcher,
        pni_case_mode=pni_case_mode,
    )
    if not incremental_cache_enabled:
        cache_inf_inventory: list[Path] = []
    elif any(not rule.bus for rule in exclusion_matcher.rules):
        cache_inf_inventory = _inf_inventory(
            case_root,
            pni_case_mode=pni_case_mode,
        )
    else:
        cache_inf_inventory = inf_inventory
    scope_inf_paths = {
        scope.folder: (
            _selected_inf_paths(inf_inventory, scope, pni_case_mode=True)
            if pni_case_mode
            else _selected_inf_paths(inf_inventory, scope)
        )
        for scope in selected_scopes
    }
    for scope in selected_scopes:
        if not scope_inf_paths[scope.folder]:
            _log(log, f"No PSCAD run files match scope: {project_root.name} | {scope.folder}")

    voltage_keys = [str(voltage).strip() for voltage in voltages if str(voltage).strip()]
    all_inf_paths = sorted({path for paths in scope_inf_paths.values() for path in paths})
    static_source_paths = [
        *sorted(project_root.glob("Input_Data_PSCAD*.xlsx")),
        project_root / "PSCAD_log.txt",
        project_root / "Plots" / ".plottool_v3" / "limits.json",
    ]
    source_inventory = _source_file_inventory(
        project_root,
        all_inf_paths,
        static_source_paths,
    )
    run_source_manifests = _run_source_manifests(
        project_root,
        all_inf_paths,
        source_inventory,
    )
    inf_descriptor_cache = _read_inf_descriptor_cache(all_inf_paths, total_workers, check_cancel, log)
    if progress is not None:
        progress(5, 100, f"Envelope inputs ready: {project_root.name}")
    sustained_source_files_by_scope = {}
    if sustained_settings_obj.enabled:
        static_source_files = _sustained_source_manifest(
            project_root,
            [],
            source_inventory=source_inventory,
        )
        sustained_source_files_by_scope = {
            scope.folder: _sustained_source_manifest(
                project_root,
                scope_inf_paths[scope.folder],
                static_files=static_source_files,
                source_inventory=source_inventory,
            )
            for scope in selected_scopes
        }

    calculation_settings = {
        "project_timing": project_timing,
        "time_step": time_step,
        "time_end": time_end,
        "fallback_frequency": fallback_frequency,
        "pni_case_mode": bool(pni_case_mode),
        "high_voltage_limit_factor": limit_factor,
        "nonconv_cb_iip_limit": cb_iip_limit,
        "nonconv_cb_iir_limit": cb_iir_limit,
        "voltage_configs": voltage_configs,
        "exclusions": [rule.to_dict() for rule in exclusion_matcher.rules],
        "high_voltage_proposals": high_voltage_proposals or [],
        "high_voltage_include_overrides": sorted(include_override_keys),
        "stat": df_stat,
        "nonconv": df_nonconv,
        "resonance": resonance_settings_obj,
        "event_times": event_times or {},
        "sustained": sustained_settings_obj,
        "sustained_limits": sustained_limits_by_voltage,
        "sustained_limit_warnings": sustained_limit_warnings,
        "sustained_sources": sustained_source_files_by_scope,
    }
    calculation_settings.update(_sustained_cache_versions(sustained_settings_obj))
    presentation_settings = {
        "build_charts": build_charts,
        "chart_axis_limits": chart_axis_limits,
        "chart_y_limits_by_voltage": envelope_chart_y_limits_by_voltage,
        "chart_show_sa_label": envelope_chart_show_sa_label,
        "chart_move_labels": envelope_chart_move_labels,
        "chart_top_left_cell": envelope_chart_top_left_cell,
        "chart_size": chart_size,
    }
    if create_dashboard_csvs:
        presentation_settings["dashboard_csvs_enabled"] = True
        presentation_settings["dashboard_csv_contract_version"] = 3

    dashboard_peak_grid_supported = bool(
        create_dashboard_csvs and _dashboard_peak_grid_supported(time_step)
    )
    dashboard_peak_status_by_scope: dict[str, str] = {}
    if create_dashboard_csvs and not dashboard_peak_grid_supported:
        for scope in selected_scopes:
            _log(
                log,
                f"Envelope dashboard peaks not generated for scope '{scope.folder}': "
                f"ranked step {time_step:.6g} s is unsupported; "
                f"{RUN_ENVELOPE_PEAK_FILENAME} requires a "
                f"{RUN_ENVELOPE_PEAK_STEP_SECONDS:.3f} s grid. "
                "LGp.csv and LLp.csv will still be written.",
            )

    manifest_payload = {
        "version": ENVELOPE_MANIFEST_VERSION,
        "calculation_version": ENVELOPE_CALCULATION_VERSION,
        "presentation_version": ENVELOPE_PRESENTATION_VERSION,
        "scopes": [
            {
                "name": scope.name,
                "mode": scope.mode,
                "tokens": list(scope.tokens),
            }
            for scope in selected_scopes
        ],
        "scope_inf_paths": {
            scope.folder: [
                _relative_project_path(project_root, path)
                for path in scope_inf_paths[scope.folder]
            ]
            for scope in selected_scopes
        },
        "voltages": voltage_keys,
        "sources": {
            _relative_project_path(project_root, path): source_manifest
            for path, source_manifest in run_source_manifests.items()
        },
        "calculation": calculation_settings,
        "presentation": presentation_settings,
    }
    calculation_payload = {
        "version": ENVELOPE_CALCULATION_VERSION,
        "scopes": manifest_payload["scopes"],
        "scope_inf_paths": manifest_payload["scope_inf_paths"],
        "voltages": voltage_keys,
        "sources": manifest_payload["sources"],
        "settings": calculation_settings,
    }
    calculation_signature = _cache_signature(calculation_payload)
    presentation_signature = _cache_signature(
        {
            "version": ENVELOPE_PRESENTATION_VERSION,
            "calculation_signature": calculation_signature,
            "settings": presentation_settings,
        }
    )
    validate_run_peak_output = bool(create_dashboard_csvs)
    cached_manifest = _envelope_manifest_payload(
        project_root,
        calculation_signature,
        validate_run_peak_output=validate_run_peak_output,
    )
    if cached_manifest is not None:
        if cached_manifest.get("presentation_signature") == presentation_signature:
            cached_outputs = _envelope_manifest_matches(
                project_root,
                calculation_signature,
                validate_run_peak_output=validate_run_peak_output,
            )
            if cached_outputs is not None:
                _log(log, f"Skipping unchanged envelope build: {project_root.name}")
                if progress is not None:
                    progress(100, 100, f"Envelope cache ready: {project_root.name}")
                return cached_outputs
        else:
            refreshed_outputs = _refresh_cached_presentation(
                project_root,
                cached_manifest,
                voltage_keys,
                selected_scopes,
                chart_axis_limits,
                envelope_chart_y_limits_by_voltage,
                event_times,
                envelope_chart_show_sa_label,
                envelope_chart_move_labels,
                envelope_chart_top_left_cell,
                chart_size,
                build_charts,
                bool(create_dashboard_csvs),
                dashboard_peak_grid_supported,
                log,
                check_cancel,
                calculation_signature,
                presentation_signature,
            )
            if refreshed_outputs is not None:
                if progress is not None:
                    progress(100, 100, f"Envelope charts refreshed: {project_root.name}")
                return refreshed_outputs

    cached_run_data_by_voltage: dict[
        str,
        dict[Path, envelope_data_cache.RunData],
    ] = {}
    run_data_cache_signatures: dict[str, str] = {}
    source_signatures = {
        path: _cache_signature(manifest)
        for path, manifest in run_source_manifests.items()
    }
    cache_hits = 0
    cache_candidates = 0
    if incremental_cache_enabled and all_inf_paths and voltage_keys:
        with envelope_data_cache.RunDataCache(project_root) as run_cache:
            for voltage_key in voltage_keys:
                config = voltage_configs.get(voltage_key)
                if config is None:
                    continue
                run_signature = _run_data_cache_signature(
                    voltage_key,
                    config.bus_prefix,
                    config.um,
                    limit_factor,
                    time_step,
                    time_end,
                    fallback_frequency,
                    sustained_worker_settings,
                    sustained_limits_by_voltage.get(voltage_key),
                    project_frequency or fallback_frequency,
                    pni_case_mode,
                )
                run_data_cache_signatures[voltage_key] = run_signature
                voltage_cache: dict[Path, envelope_data_cache.RunData] = {}
                for inf_path in all_inf_paths:
                    source_signature = source_signatures.get(inf_path)
                    if source_signature is None:
                        continue
                    cache_candidates += 1
                    cached = run_cache.get(
                        _run_data_cache_key(project_root, voltage_key, inf_path),
                        run_signature,
                        source_signature,
                    )
                    if cached is not None:
                        voltage_cache[inf_path] = cached
                        cache_hits += 1
                cached_run_data_by_voltage[voltage_key] = voltage_cache
        _log(
            log,
            f"Incremental run-data cache: {cache_hits}/{cache_candidates} valid runs reused",
        )
    elif incremental_cache_enabled:
        _log(log, "Incremental run-data cache: enabled; no eligible runs")
    else:
        _log(log, "Incremental run-data cache: disabled for this project")

    chart_inputs: list[tuple[str, Path, Path]] = []
    data_outputs: list[Path] = []
    result_outputs: list[Path] = []
    resonance_results: list[resonance_checks.ResonanceResult] = []
    sustained_results: dict[tuple[str, str], sustained_sdpf.SustainedSDPFResult | None] = {}
    sustained_observations: dict[tuple[str, str], list[sustained_sdpf.SustainedSDPFResult]] = {}
    sustained_signature_inputs: dict[tuple[str, str], dict[str, Any]] = {}
    dashboard_csv_fragments: list[tuple[str, str, Path, int]] = []
    dashboard_csv_outputs: list[Path] = []
    dashboard_csv_temp_dir: Path | None = None
    _log(
        log,
        "Envelope worker plan: "
        f"logical CPUs={detected_logical_cpu_count()}; "
        f"shared run-read pool={total_workers}; voltage reads concurrent",
    )

    voltage_count = max(1, len(voltage_keys))

    def build_voltage(voltage_key: str) -> _VoltageBuildResult:
        voltage_index = voltage_keys.index(voltage_key)

        def voltage_progress(current: int, total: int, message: str) -> None:
            if progress is None:
                return
            fraction = 1.0 if total <= 0 else max(0.0, min(1.0, current / total))
            local_percent = fraction * 100.0
            overall_percent = 5 + int(
                ((voltage_index + local_percent / 100.0) / voltage_count) * 85
            )
            progress(
                min(90, overall_percent),
                100,
                f"{message} | {project_root.name}",
            )

        return _build_voltage_workbooks(
            project_root,
            selected_scopes,
            scope_inf_paths,
            all_inf_paths,
            inf_descriptor_cache,
            voltage_key,
            voltage_configs,
            exclusion_matcher,
            high_voltage_proposals or [],
            include_override_keys,
            limit_factor,
            time_step,
            time_end,
            fallback_frequency,
            df_stat,
            df_nonconv,
            total_workers,
            log,
            check_cancel,
            notify_frequency_fallback,
            resonance_settings_obj,
            event_times,
            executor,
            sustained_worker_settings,
            sustained_limits_by_voltage.get(voltage_key),
            project_frequency or fallback_frequency,
            sustained_source_files_by_scope,
            cached_run_data=(
                cached_run_data_by_voltage.get(voltage_key, {})
                if incremental_cache_enabled
                else None
            ),
            progress=voltage_progress,
            dashboard_csv_temp_dir=dashboard_csv_temp_dir,
            pni_case_mode=pni_case_mode,
        )

    cache_updates_by_voltage: dict[str, dict[Path, envelope_data_cache.RunData]] = {}
    with ExitStack() as build_stack:
        if create_dashboard_csvs:
            dashboard_csv_temp_dir = Path(
                build_stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="pscad-envelope-dashboard-")
                )
            )
        with ProcessPoolExecutor(max_workers=total_workers) as executor:
            if len(voltage_keys) > 1:
                with ThreadPoolExecutor(max_workers=min(len(voltage_keys), 3)) as voltage_executor:
                    voltage_futures = {
                        voltage_key: voltage_executor.submit(build_voltage, voltage_key)
                        for voltage_key in voltage_keys
                    }
                    voltage_results = [
                        voltage_futures[voltage_key].result()
                        for voltage_key in voltage_keys
                    ]
            else:
                voltage_results = [build_voltage(voltage_key) for voltage_key in voltage_keys]

            for voltage_key, result in zip(voltage_keys, voltage_results):
                chart_inputs.extend(result.chart_inputs)
                data_outputs.extend(result.data_outputs)
                resonance_results.extend(result.resonance_results)
                sustained_results.update(result.sustained_results)
                sustained_observations.update(result.sustained_observations)
                sustained_signature_inputs.update(result.sustained_signature_inputs)
                dashboard_csv_fragments.extend(result.dashboard_csv_fragments)
                if result.cache_updates:
                    cache_updates_by_voltage[voltage_key] = result.cache_updates

        if dashboard_csv_temp_dir is not None:
            dashboard_csv_outputs = _write_dashboard_csv_outputs(
                project_root,
                selected_scopes,
                dashboard_csv_fragments,
                log,
                check_cancel,
                include_run_envelope_peaks=dashboard_peak_grid_supported,
                invalidate_missing_run_envelope_peaks=not dashboard_peak_grid_supported,
                peak_status_by_scope=dashboard_peak_status_by_scope,
            )

    if progress is not None:
        progress(90, 100, f"Envelope calculations complete: {project_root.name}")

    cache_path = storage.project_envelope_data_cache_path(project_root)
    if incremental_cache_enabled and (
        cache_updates_by_voltage or cache_inf_inventory or cache_path.is_file()
    ):
        cache_started = time.perf_counter()
        cache_rows_written = 0
        with envelope_data_cache.RunDataCache(project_root) as run_cache:
            for voltage_key, updates in cache_updates_by_voltage.items():
                run_signature = run_data_cache_signatures.get(voltage_key)
                if run_signature is None:
                    continue
                for inf_path, run_data in updates.items():
                    source_signature = source_signatures.get(inf_path)
                    if source_signature is None:
                        continue
                    run_cache.put(
                        _run_data_cache_key(project_root, voltage_key, inf_path),
                        run_signature,
                        source_signature,
                        run_data,
                    )
                    cache_rows_written += 1
            valid_cache_keys = {
                _run_data_cache_key(project_root, str(voltage), inf_path)
                for voltage in set(voltage_configs) | set(voltage_keys)
                for inf_path in cache_inf_inventory
            }
            run_cache.prune(valid_cache_keys)
        _log(
            log,
            f"Envelope run-data cache write finished: {cache_rows_written} rows | "
            f"{_elapsed(cache_started)}",
        )

    if sustained_settings_obj.enabled:
        for scope in selected_scopes:
            scope_results = {
                voltage: sustained_results.get((scope.folder, voltage))
                for voltage in voltage_keys
                if (scope.folder, voltage) in sustained_results
            }
            scope_observations = {
                voltage: sustained_observations.get((scope.folder, voltage), [])
                for voltage in voltage_keys
                if (scope.folder, voltage) in sustained_observations
            }
            scope_signature_inputs = {
                voltage: sustained_signature_inputs.get((scope.folder, voltage), {})
                for voltage in scope_results
            }
            result_started = time.perf_counter()
            result_path = sustained_sdpf.save_results(
                project_root,
                scope.folder,
                sustained_settings_obj,
                scope_results,
                sustained_limit_warnings,
                scope_signature_inputs,
                observations_by_voltage=scope_observations,
            )
            outputs.append(result_path)
            result_outputs.append(result_path)
            _log(
                log,
                f"Sustained SDPF result saved: {result_path} | "
                f"persist={_elapsed(result_started)}",
            )
            summary_started = time.perf_counter()
            summary_path = sustained_sdpf.write_summary_workbook(
                project_root,
                scope.folder,
                scope_observations,
                sustained_limits_by_voltage,
                settings=sustained_settings_obj,
                frequency_hz=project_frequency or fallback_frequency,
            )
            data_outputs.append(summary_path)
            sustained_summary_outputs.append(summary_path)
            _log(
                log,
                f"Sustained SDPF ranked summary saved: {summary_path} | "
                f"write={_elapsed(summary_started)}",
            )
    else:
        for scope in selected_scopes:
            stale_result = sustained_sdpf.result_path(project_root, scope.folder)
            try:
                stale_result.unlink(missing_ok=True)
            except OSError:
                _log(log, f"Could not remove obsolete Sustained SDPF result: {stale_result}")
            stale_summary = sustained_sdpf.summary_path(project_root, scope.folder)
            try:
                stale_summary.unlink(missing_ok=True)
            except OSError:
                _log(log, f"Could not remove obsolete Sustained SDPF summary: {stale_summary}")
            sustained_sdpf_heatmap.clear_heatmaps(project_root, scope.folder)

    resonance_workbooks: list[Path] = []
    if resonance_settings_obj.enabled:
        resonance_started = time.perf_counter()
        for workbook_path in resonance_checks.write_workbooks(
            project_root,
            selected_scopes,
            resonance_results,
            resonance_settings_obj,
            event_times,
        ):
            resonance_workbooks.append(workbook_path)
            _log(log, f"Resonance checks workbook finished: {workbook_path}")
        _log(log, f"Resonance workbook phase finished: {_elapsed(resonance_started)}")

    if build_charts:
        chart_inputs.sort(key=lambda item: (voltage_keys.index(item[0]) if item[0] in voltage_keys else 999, str(item[1])))
        with ExitStack() as stack:
            excel = stack.enter_context(excel_app()) if data_outputs or chart_inputs or resonance_workbooks else None
            for workbook_path in data_outputs:
                autofit_workbook(excel, workbook_path)
                _log(log, f"Envelope workbook columns autofitted: {workbook_path.name}")
            outputs.extend(sustained_summary_outputs)
            for voltage_key, envelope_path, combined_path in chart_inputs:
                chart_started = time.perf_counter()
                create_combined_envelope_plot(
                    envelope_path,
                    combined_path,
                    excel,
                    axis_limits_override=chart_axis_limits,
                    axis_limits_by_voltage=envelope_chart_y_limits_by_voltage,
                    event_times=event_times,
                    show_sa_label=envelope_chart_show_sa_label,
                    move_labels=envelope_chart_move_labels,
                    chart_top_left_cell=envelope_chart_top_left_cell,
                    chart_size=chart_size,
                )
                outputs.append(combined_path)
                _log(log, f"Envelope chart finished: {voltage_key} kV | {combined_path.name} | {_elapsed(chart_started)}")
            for workbook_path in resonance_workbooks:
                chart_started = time.perf_counter()
                if create_resonance_check_charts(
                    workbook_path,
                    excel,
                    x_max=chart_axis_limits["x_max"],
                    x_major=chart_axis_limits["x_major"],
                ):
                    _log(log, f"Analysis charts finished: {workbook_path.name} | {_elapsed(chart_started)}")
    else:
        if data_outputs:
            with excel_app() as excel:
                for workbook_path in data_outputs:
                    autofit_workbook(excel, workbook_path)
                    _log(log, f"Envelope workbook columns autofitted: {workbook_path.name}")
        outputs.extend(data_outputs)
        outputs.extend(resonance_workbooks)

    manifest_outputs = [
        *outputs,
        *data_outputs,
        *resonance_workbooks,
        *(combined_path for _voltage, _envelope_path, combined_path in chart_inputs),
        *dashboard_csv_outputs,
    ]
    artifacts = {
        "result_outputs": [
            _relative_project_path(project_root, path) for path in result_outputs
        ],
        "data_outputs": [
            _relative_project_path(project_root, path) for path in data_outputs
        ],
        "sustained_summary_outputs": [
            _relative_project_path(project_root, path)
            for path in sustained_summary_outputs
        ],
        "dashboard_csv_outputs": [
            _relative_project_path(project_root, path)
            for path in dashboard_csv_outputs
        ],
        "resonance_workbooks": [
            _relative_project_path(project_root, path)
            for path in resonance_workbooks
        ],
        "chart_inputs": [
            {
                "voltage": voltage,
                "envelope": _relative_project_path(project_root, envelope_path),
                "combined": _relative_project_path(project_root, combined_path),
            }
            for voltage, envelope_path, combined_path in chart_inputs
        ],
    }
    if create_dashboard_csvs:
        artifacts["run_envelope_peaks_status_by_scope"] = (
            dashboard_peak_status_by_scope
        )
    _write_envelope_manifest(
        project_root,
        calculation_signature,
        manifest_outputs,
        return_outputs=outputs,
        presentation_signature=presentation_signature,
        artifacts=artifacts,
        calculation_outputs=[
            *result_outputs,
            *data_outputs,
            *resonance_workbooks,
            *dashboard_csv_outputs,
        ],
        presentation_outputs=[combined_path for _v, _e, combined_path in chart_inputs],
    )
    _log(log, f"Envelope build total: {project_root.name} | {_elapsed(started)}")
    if progress is not None:
        progress(100, 100, f"Envelopes ready: {project_root.name}")
    return outputs


def _elapsed(started: float) -> str:
    return f"{time.perf_counter() - started:.1f}s"


def _configured_worker_count(envelope_workers: int | None = None) -> int:
    raw_value = envelope_workers
    if raw_value is None:
        raw_value = os.environ.get(MAX_WORKERS_ENV, str(DEFAULT_ENVELOPE_WORKERS))
    try:
        configured = int(raw_value)
    except (TypeError, ValueError):
        configured = 0
    return min(MAX_ENVELOPE_WORKERS, configured) if configured > 0 else _automatic_worker_count()


def _automatic_worker_count() -> int:
    return automatic_worker_count()


def _nominal_voltage_from_key(voltage_key: str, default: float) -> float:
    try:
        number = float(str(voltage_key).strip())
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) and number > 0 else default


def _high_voltage_key(
    voltage: object,
    case: object,
    run: object,
    bus: object,
) -> tuple[str, str, int, str] | None:
    try:
        run_number = int(run)
    except (TypeError, ValueError):
        return None
    voltage_key = normalize_voltage(voltage)
    case_key = str(case).strip().casefold()
    bus_key = str(bus).strip().casefold()
    if not voltage_key or not case_key or not bus_key:
        return None
    return voltage_key, case_key, run_number, bus_key


def _chart_axis_limits(x_max: float | None, x_major: float | None) -> dict[str, float | None]:
    return {
        "x_max": float(x_max) if x_max is not None and x_max > 0 else None,
        "x_major": float(x_major) if x_major is not None and x_major > 0 else None,
    }


def _build_voltage_workbooks(
    project_root: Path,
    selected_scopes: list[ScopeEntry],
    scope_inf_paths: dict[str, list[Path]],
    all_inf_paths: list[Path],
    inf_descriptor_cache: dict[Path, list[InfDescriptor]],
    voltage_key: str,
    voltage_configs,
    exclusion_matcher: ExclusionMatcher,
    high_voltage_proposals: list[dict[str, object]],
    high_voltage_include_overrides: set[tuple[str, str, int, str]],
    high_voltage_limit_factor: float,
    time_step: float,
    time_end: float,
    fallback_frequency: float,
    df_stat: pd.DataFrame,
    df_nonconv: pd.DataFrame,
    worker_count: int,
    log: LogFn | None,
    check_cancel: CancelFn | None,
    frequency_fallback: FrequencyFallbackFn | None = None,
    resonance_settings: resonance_checks.ResonanceSettings | None = None,
    event_times: dict[str, float] | None = None,
    run_executor: Executor | None = None,
    sustained_settings: sustained_sdpf.SustainedSDPFSettings | None = None,
    sustained_limits: sustained_sdpf.SDPFVoltageLimits | None = None,
    sustained_frequency: float | None = None,
    sustained_source_files_by_scope: dict[str, list[dict[str, Any]]] | None = None,
    cached_run_data: Mapping[Path, envelope_data_cache.RunData] | None = None,
    progress: ProgressFn | None = None,
    dashboard_csv_temp_dir: Path | None = None,
    pni_case_mode: bool = False,
) -> _VoltageBuildResult:
    started = time.perf_counter()
    _cancel(check_cancel)
    config = voltage_configs.get(voltage_key)
    if config is None:
        _log(log, f"Envelope voltage skipped; no MM_blocks Um config: {voltage_key} kV")
        return _VoltageBuildResult([], [], [])

    if not all_inf_paths:
        return _VoltageBuildResult([], [], [])

    bus_prefix, bus_um = config.bus_prefix, config.um
    nominal_voltage = _nominal_voltage_from_key(voltage_key, bus_um)

    cache_enabled = cached_run_data is not None
    missing_inf_paths = (
        [path for path in all_inf_paths if path not in cached_run_data]
        if cache_enabled
        else all_inf_paths
    )
    _log(
        log,
        f"Envelope source read started: {voltage_key} kV | "
        f"{len(missing_inf_paths)} of {len(all_inf_paths)} unique runs",
    )
    if progress is not None:
        progress(0, 100, f"Reading envelope runs: {voltage_key} kV")
    read_started = time.perf_counter()

    def read_progress(current: int, total: int, message: str) -> None:
        if progress is None:
            return
        fraction = 1.0 if total <= 0 else max(0.0, min(1.0, current / total))
        progress(5 + int(round(fraction * 45)), 100, message)

    if cache_enabled:
        fresh_run_data = _read_voltage_runs(
            missing_inf_paths,
            voltage_key,
            bus_prefix,
            bus_um,
            ExclusionMatcher(),
            worker_count,
            log,
            check_cancel,
            high_voltage_include_overrides=None,
            high_voltage_limit_factor=high_voltage_limit_factor,
            time_step=time_step,
            time_end=time_end,
            fallback_frequency=fallback_frequency,
            frequency_fallback=frequency_fallback,
            inf_descriptor_cache=inf_descriptor_cache,
            executor=run_executor,
            process_pool=isinstance(run_executor, ProcessPoolExecutor),
            sustained_settings=sustained_settings,
            sustained_limits=sustained_limits,
            sustained_frequency=sustained_frequency,
            retain_high_voltage_buses=True,
            progress=read_progress,
            pni_case_mode=pni_case_mode,
        )
        raw_run_data = {**cached_run_data, **fresh_run_data}
        run_data = _filter_cached_run_data(
            raw_run_data,
            voltage_key,
            exclusion_matcher,
            high_voltage_include_overrides,
            pni_case_mode=pni_case_mode,
        )
    else:
        fresh_run_data = _read_voltage_runs(
            all_inf_paths,
            voltage_key,
            bus_prefix,
            bus_um,
            exclusion_matcher,
            worker_count,
            log,
            check_cancel,
            high_voltage_include_overrides=high_voltage_include_overrides,
            high_voltage_limit_factor=high_voltage_limit_factor,
            time_step=time_step,
            time_end=time_end,
            fallback_frequency=fallback_frequency,
            frequency_fallback=frequency_fallback,
            inf_descriptor_cache=inf_descriptor_cache,
            executor=run_executor,
            process_pool=isinstance(run_executor, ProcessPoolExecutor),
            sustained_settings=sustained_settings,
            sustained_limits=sustained_limits,
            sustained_frequency=sustained_frequency,
            progress=read_progress,
            pni_case_mode=pni_case_mode,
        )
        run_data = fresh_run_data
    _log(log, f"Envelope source read finished: {voltage_key} kV | {_elapsed(read_started)}")
    if progress is not None:
        progress(50, 100, f"Merging envelope data: {voltage_key} kV")

    chart_inputs: list[tuple[str, Path, Path]] = []
    data_outputs: list[Path] = []
    dashboard_csv_fragments: list[tuple[str, str, Path, int]] = []
    resonance_results: list[resonance_checks.ResonanceResult] = []
    sustained_results: dict[tuple[str, str], sustained_sdpf.SustainedSDPFResult | None] = {}
    sustained_observations: dict[tuple[str, str], list[sustained_sdpf.SustainedSDPFResult]] = {}
    sustained_signature_inputs: dict[tuple[str, str], dict[str, Any]] = {}
    resonance_settings = resonance_settings or resonance_checks.ResonanceSettings()
    scope_count = max(1, len(selected_scopes))
    for scope_index, scope in enumerate(selected_scopes):
        inf_paths = scope_inf_paths[scope.folder]
        if not inf_paths:
            continue

        _cancel(check_cancel)
        if progress is not None:
            progress(
                50 + int((scope_index / scope_count) * 45),
                100,
                f"Merging envelope data: {scope.folder} | {voltage_key} kV",
            )
        scope_started = time.perf_counter()
        _log(log, f"Envelope merge started: {scope.folder} | {voltage_key} kV | {len(inf_paths)} runs")
        entries, high_voltage, sustained_rows = _entries_for_inf_paths(inf_paths, run_data)
        if dashboard_csv_temp_dir is not None:
            dashboard_csv_fragments.extend(
                _write_dashboard_csv_fragments(
                    dashboard_csv_temp_dir,
                    voltage_key,
                    scope.folder,
                    entries,
                    df_stat,
                    time_step,
                    check_cancel,
                )
            )
        if resonance_settings.enabled:
            records = []
            for voltage_type in resonance_checks.VOLTAGE_TYPES:
                records.extend(
                    resonance_checks.records_from_entries(
                        scope.folder,
                        voltage_key,
                        voltage_type,
                        nominal_voltage,
                        entries,
                    )
                )
            scope_results = resonance_checks.analyze_records(records, resonance_settings, event_times)
            resonance_results.extend(scope_results)
            _log(
                log,
                f"Resonance checks finished: {scope.folder} | {voltage_key} kV | selected={len(scope_results)}",
            )
        if sustained_settings is not None and sustained_settings.enabled and sustained_limits is not None:
            assessment_frequency = sustained_frequency or fallback_frequency
            signature, signature_inputs = _sustained_signature(
                project_root,
                scope.folder,
                voltage_key,
                inf_paths,
                sustained_settings,
                sustained_limits,
                sustained_frequency,
                exclusion_matcher,
                high_voltage_include_overrides,
                pni_case_mode=pni_case_mode,
                source_files=(sustained_source_files_by_scope or {}).get(scope.folder),
            )
            sustained_candidates = _sustained_results_for_scope(
                sustained_rows,
                scope.folder,
                voltage_key,
                sustained_settings.effective_duration(sustained_frequency or fallback_frequency),
                df_stat,
                sustained_limits,
                signature,
                sustained_settings.required_cycles(assessment_frequency),
            )
            sustained_result = sustained_sdpf.select_governing(sustained_candidates)
            key = (scope.folder, voltage_key)
            sustained_results[key] = sustained_result
            sustained_observations[key] = sustained_candidates
            sustained_signature_inputs[key] = signature_inputs
        lg_df = _final_envelope([df for measurement, df in entries if measurement == "LGp"], df_stat, time_step)
        ll_df = _final_envelope([df for measurement, df in entries if measurement == "LLp"], df_stat, time_step)
        if lg_df.empty or ll_df.empty:
            _log(log, f"No waveform envelope data: {scope.folder} | {voltage_key} kV")
            continue
        high_voltage_df = _high_voltage_exclusion_dataframe(
            high_voltage,
            high_voltage_proposals,
            voltage_key,
            inf_paths,
            df_stat,
            pni_case_mode=pni_case_mode,
            available_keys={
                key
                for inf_path in inf_paths
                if inf_path in inf_descriptor_cache
                for descriptor in inf_descriptor_cache[inf_path]
                if descriptor.Group.startswith(bus_prefix)
                and "p_" in descriptor.Description
                for case, run in [
                    case_run_from_inf_path(
                        inf_path,
                        pni_case_mode=pni_case_mode,
                    )
                ]
                if (
                    key := _high_voltage_key(
                        voltage_key,
                        case,
                        run,
                        descriptor.Group,
                    )
                )
                is not None
            },
        )
        high_voltage_df = _filter_dataframe_by_scope(high_voltage_df, scope)
        nonconv_df = _filter_dataframe_by_scope(df_nonconv, scope)

        write_started = time.perf_counter()
        envelope_path = project_root / "Voltage_envelope" / scope.folder / f"MM_{voltage_key}.xlsx"
        combined_path = envelope_path.with_name(f"{envelope_path.stem}_with_combined_plot.xlsx")
        _write_workbook(envelope_path, lg_df, ll_df, nonconv_df, high_voltage_df)
        data_outputs.append(envelope_path)
        chart_inputs.append((voltage_key, envelope_path, combined_path))
        _log(
            log,
            f"Envelope workbook finished: {scope.folder} | {voltage_key} kV | "
            f"LG rows={len(lg_df)}, LL rows={len(ll_df)} | merge+write={_elapsed(scope_started)}, write={_elapsed(write_started)}",
        )

    _log(log, f"Envelope voltage finished: {voltage_key} kV | {_elapsed(started)}")
    if progress is not None:
        progress(100, 100, f"Envelope voltage ready: {voltage_key} kV")
    return _VoltageBuildResult(
        chart_inputs=chart_inputs,
        resonance_results=resonance_results,
        data_outputs=data_outputs,
        sustained_results=sustained_results,
        sustained_observations=sustained_observations,
        sustained_signature_inputs=sustained_signature_inputs,
        cache_updates=fresh_run_data if cache_enabled else {},
        dashboard_csv_fragments=dashboard_csv_fragments,
    )


def _dashboard_case_name(run_key: object) -> str:
    value = str(run_key)
    case, separator, run = value.rpartition("-")
    return case if separator and run.isdigit() else value


def _dashboard_case_run(run_key: object) -> tuple[str, int] | None:
    value = str(run_key).strip()
    case, separator, run = value.rpartition("-")
    if not separator or not case.strip() or not run.isdigit():
        return None
    return case.strip(), int(run)


def _dashboard_peak_grid_supported(time_step: float) -> bool:
    return math.isclose(
        float(time_step),
        RUN_ENVELOPE_PEAK_STEP_SECONDS,
        rel_tol=0.0,
        abs_tol=1e-12,
    )


def _dashboard_rank_peak_values(
    source_dfs: list[pd.DataFrame],
) -> tuple[float | None, float | None]:
    """Return ranked Max_all values without materialising a per-run envelope."""
    ranks = (RUN_ENVELOPE_PEAK_SFO_INDEX, RUN_ENVELOPE_PEAK_TOV_INDEX)
    phase_values = np.full((3, len(ranks)), -np.inf, dtype=float)
    for source_df in source_dfs:
        for phase_index, phase in enumerate(("A", "B", "C")):
            column = f"Max_{phase}"
            if column not in source_df.columns:
                continue
            values = source_df[column].to_numpy(dtype=float)
            if not len(values):
                continue
            ranked = np.where(np.isnan(values), -np.inf, values)
            positions = {
                rank: len(values) - rank - 1
                for rank in ranks
                if len(values) > rank
            }
            if not positions:
                continue
            partitioned = np.partition(ranked, tuple(sorted(set(positions.values()))))
            for rank_index, rank in enumerate(ranks):
                position = positions.get(rank)
                if position is not None:
                    phase_values[phase_index, rank_index] = max(
                        phase_values[phase_index, rank_index],
                        float(partitioned[position]),
                    )

    # _reduce_merge replaces a rank made only from NaNs with NaN and rounds
    # each phase before _organize_phase_columns calculates Max_all.
    phase_values = np.round(phase_values, 1)
    phase_values[phase_values == -np.inf] = np.nan
    result: list[float | None] = []
    for rank_index in range(len(ranks)):
        available = phase_values[:, rank_index]
        available = available[~np.isnan(available)]
        value = float(available.max()) if len(available) else math.nan
        result.append(value if math.isfinite(value) else None)
    return result[0], result[1]


def _dashboard_envelope(
    source_dfs: list[pd.DataFrame],
    df_stat: pd.DataFrame,
    time_step: float,
) -> pd.DataFrame:
    merged = _final_envelope(source_dfs, df_stat, time_step)
    if merged.empty:
        return pd.DataFrame(columns=DASHBOARD_ENVELOPE_HEADERS)
    dashboard = merged[
        [
            "Time (s)",
            "Max_A", "Max_B", "Max_C",
            "MM_name_A", "MM_name_B", "MM_name_C",
            "Max_all", "Case_all", "Run_all", "Fault_type_all", "MM_name_all",
        ]
    ].copy()
    dashboard.rename(
        columns={
            "Case_all": "Case",
            "Run_all": "Run",
            "Fault_type_all": "Fault_type",
        },
        inplace=True,
    )
    return dashboard[DASHBOARD_ENVELOPE_HEADERS]


def _write_dashboard_csv_fragments(
    temp_dir: Path,
    voltage_key: str,
    scope_folder: str,
    entries: list[tuple[str, pd.DataFrame]],
    df_stat: pd.DataFrame,
    time_step: float,
    check_cancel: CancelFn | None,
) -> list[tuple[str, str, Path, int]]:
    grouped: dict[str, dict[tuple[str, str], list[pd.DataFrame]]] = {
        "LGp": {},
        "LLp": {},
    }
    peak_sources: dict[
        tuple[str, int, str],
        dict[str, list[pd.DataFrame]],
    ] | None = {} if _dashboard_peak_grid_supported(time_step) else None
    for measurement, frame in entries:
        if measurement not in grouped or frame.empty:
            continue
        if not {"Case", "MM_name"} <= set(frame.columns):
            continue
        case = _dashboard_case_name(frame["Case"].iloc[0])
        bus = str(frame["MM_name"].iloc[0]).strip()
        if not case or not bus or bus.casefold() == "nan":
            continue
        grouped[measurement].setdefault((case, bus), []).append(frame)
        if peak_sources is not None:
            case_run = _dashboard_case_run(frame["Case"].iloc[0])
            if case_run is not None:
                case, run = case_run
                peak_sources.setdefault((case, run, bus), {}).setdefault(
                    measurement, []
                ).append(frame)

    fragments: list[tuple[str, str, Path, int]] = []
    for measurement, case_bus_sources in grouped.items():
        _cancel(check_cancel)
        key = f"{scope_folder}\0{voltage_key}\0{measurement}".encode("utf-8")
        token = hashlib.blake2b(key, digest_size=12).hexdigest()
        fragment_path = temp_dir / f"{token}.csv"
        wrote_rows = 0
        wrote_header = False
        with fragment_path.open("w", encoding="utf-8", newline="") as stream:
            for source_dfs in case_bus_sources.values():
                _cancel(check_cancel)
                envelope = _dashboard_envelope(source_dfs, df_stat, time_step)
                if envelope.empty:
                    continue
                envelope.to_csv(stream, index=False, header=not wrote_header)
                wrote_header = True
                wrote_rows += len(envelope)
            if not wrote_header:
                pd.DataFrame(columns=DASHBOARD_ENVELOPE_HEADERS).to_csv(
                    stream, index=False
                )
        fragments.append((scope_folder, measurement, fragment_path, wrote_rows))

    if peak_sources is not None:
        key = f"{scope_folder}\0{voltage_key}\0{RUN_ENVELOPE_PEAK_FRAGMENT}".encode(
            "utf-8"
        )
        token = hashlib.blake2b(key, digest_size=12).hexdigest()
        fragment_path = temp_dir / f"{token}.csv"
        fault_types = _fault_types_by_case_run(df_stat)
        peak_rows: list[dict[str, Any]] = []
        for (case, run, mm_id), by_measurement in peak_sources.items():
            _cancel(check_cancel)
            row: dict[str, Any] = {
                "Case": case,
                "Run": run,
                "Fault_type": fault_types.get((case.casefold(), run), ""),
                "MM_ID": mm_id,
                **{column: None for column in DASHBOARD_PEAK_HEADERS[4:]},
            }
            for measurement, source_dfs in by_measurement.items():
                sfo_value, tov_value = _dashboard_rank_peak_values(source_dfs)
                sfo_column, tov_column = (
                    ("LG_SFO_kV_peak", "LG_TOV_kV_peak")
                    if measurement == "LGp"
                    else ("LL_SFO_kV_peak", "LL_TOV_kV_peak")
                )
                row[sfo_column] = sfo_value
                row[tov_column] = tov_value
            if any(row[column] is not None for column in DASHBOARD_PEAK_HEADERS[4:]):
                peak_rows.append(row)

        peak_rows.sort(
            key=lambda row: (
                sustained_sdpf_heatmap._natural_key(row["Case"]),
                int(row["Run"]),
                sustained_sdpf_heatmap._natural_key(row["MM_ID"]),
            )
        )
        with fragment_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=DASHBOARD_PEAK_HEADERS,
                lineterminator="\n",
            )
            writer.writeheader()
            for row in peak_rows:
                _cancel(check_cancel)
                writer.writerow(
                    {
                        column: "" if row[column] is None else row[column]
                        for column in DASHBOARD_PEAK_HEADERS
                    }
                )
        fragments.append(
            (scope_folder, RUN_ENVELOPE_PEAK_FRAGMENT, fragment_path, len(peak_rows))
        )
    return fragments


def _copy_dashboard_csv_fragment(
    source_path: Path,
    destination,
    check_cancel: CancelFn | None,
) -> None:
    with source_path.open("rb") as source:
        source.readline()
        while True:
            _cancel(check_cancel)
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            destination.write(chunk)


def _dashboard_peak_rows(
    fragments: list[tuple[Path, int]],
    check_cancel: CancelFn | None,
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, int, str], dict[str, Any]] = {}
    for fragment_path, _row_count in fragments:
        with fragment_path.open("r", encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != DASHBOARD_PEAK_HEADERS:
                raise ValueError(
                    f"Invalid run-envelope peak fragment header: {fragment_path.name}"
                )
            for source_row in reader:
                _cancel(check_cancel)
                case = str(source_row.get("Case", "")).strip()
                mm_id = str(source_row.get("MM_ID", "")).strip()
                try:
                    run = int(source_row.get("Run", ""))
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"Invalid run number in run-envelope peak fragment: {fragment_path.name}"
                    ) from exc
                if not case or not mm_id:
                    raise ValueError(
                        f"Blank identity in run-envelope peak fragment: {fragment_path.name}"
                    )
                key = (case.casefold(), run, mm_id.casefold())
                row = merged.setdefault(
                    key,
                    {
                        "Case": case,
                        "Run": run,
                        "Fault_type": "",
                        "MM_ID": mm_id,
                        **{column: None for column in DASHBOARD_PEAK_HEADERS[4:]},
                    },
                )
                fault_type = str(source_row.get("Fault_type", "")).strip()
                if not row["Fault_type"] and fault_type:
                    row["Fault_type"] = fault_type
                for column in DASHBOARD_PEAK_HEADERS[4:]:
                    raw_value = str(source_row.get(column, "")).strip()
                    if not raw_value:
                        continue
                    try:
                        value = float(raw_value)
                    except ValueError as exc:
                        raise ValueError(
                            f"Invalid {column} value in run-envelope peak fragment: "
                            f"{fragment_path.name}"
                        ) from exc
                    if not math.isfinite(value):
                        raise ValueError(
                            f"Non-finite {column} value in run-envelope peak fragment: "
                            f"{fragment_path.name}"
                        )
                    old_value = row[column]
                    if old_value is not None and old_value != value:
                        raise ValueError(
                            "Conflicting duplicate run-envelope peaks for "
                            f"{case}, run {run}, {mm_id}, {column}."
                        )
                    row[column] = value
    rows = [
        row
        for row in merged.values()
        if any(row[column] is not None for column in DASHBOARD_PEAK_HEADERS[4:])
    ]
    rows.sort(
        key=lambda row: (
            sustained_sdpf_heatmap._natural_key(row["Case"]),
            int(row["Run"]),
            sustained_sdpf_heatmap._natural_key(row["MM_ID"]),
        )
    )
    return rows


def _remove_managed_run_peak_output(
    project_root: Path,
    scope_folder: str,
    log: LogFn | None,
) -> bool | None:
    """Remove a stale peak file only when the prior manifest still owns it."""
    relative_path = (
        Path("Dashboards")
        / "Envelope"
        / scope_folder
        / RUN_ENVELOPE_PEAK_FILENAME
    )
    relative_name = relative_path.as_posix()
    output_path = project_root / relative_path
    cache = storage.load_project_analysis_cache(project_root)
    envelope = cache.get("envelope")
    if not isinstance(envelope, dict) or envelope.get("version") != ENVELOPE_MANIFEST_VERSION:
        return False
    managed_outputs = envelope.get(MANAGED_RUN_ENVELOPE_PEAKS_KEY)
    if not isinstance(managed_outputs, dict):
        return False
    record = managed_outputs.get(relative_name)
    if not isinstance(record, dict):
        return False
    managed = _file_manifest_entry(project_root, output_path) == record
    if managed:
        try:
            output_path.unlink()
        except OSError as exc:
            _log(
                log,
                f"Could not invalidate prior generated run-envelope peaks: "
                f"{scope_folder} | {exc}",
            )
            return None
    managed_outputs.pop(relative_name, None)
    envelope[MANAGED_RUN_ENVELOPE_PEAKS_KEY] = managed_outputs
    cache["envelope"] = envelope
    try:
        storage.save_project_analysis_cache(project_root, cache)
    except OSError as exc:
        _log(
            log,
            f"Could not update run-envelope peak ownership metadata: "
            f"{scope_folder} | {exc}",
        )
    return managed


def _managed_run_peak_output_record(
    project_root: Path,
    scope_folder: str,
) -> dict[str, Any] | None:
    relative_name = (
        Path("Dashboards")
        / "Envelope"
        / scope_folder
        / RUN_ENVELOPE_PEAK_FILENAME
    ).as_posix()
    envelope = storage.load_project_analysis_cache(project_root).get("envelope")
    if not isinstance(envelope, dict) or envelope.get("version") != ENVELOPE_MANIFEST_VERSION:
        return None
    managed_outputs = envelope.get(MANAGED_RUN_ENVELOPE_PEAKS_KEY)
    if not isinstance(managed_outputs, dict):
        return None
    record = managed_outputs.get(relative_name)
    if not isinstance(record, dict) or record.get("path") != relative_name:
        return None
    return record


def _write_dashboard_csv_outputs(
    project_root: Path,
    scopes: list[ScopeEntry],
    fragments: list[tuple[str, str, Path, int]],
    log: LogFn | None,
    check_cancel: CancelFn | None,
    *,
    include_run_envelope_peaks: bool = False,
    invalidate_missing_run_envelope_peaks: bool = False,
    peak_status_by_scope: dict[str, str] | None = None,
) -> list[Path]:
    fragments_by_scope_measurement: dict[tuple[str, str], list[tuple[Path, int]]] = {}
    for scope_folder, measurement, path, row_count in fragments:
        fragments_by_scope_measurement.setdefault(
            (scope_folder, measurement), []
        ).append((path, row_count))
    outputs: list[Path] = []
    for scope in scopes:
        output_dir = project_root / "Dashboards" / "Envelope" / scope.folder
        output_dir.mkdir(parents=True, exist_ok=True)
        staged: list[tuple[Path, Path, int]] = []
        peak_rows_unavailable = False
        peak_output_preserved = False
        try:
            output_specs = [
                ("LGp", "LGp.csv", DASHBOARD_ENVELOPE_HEADERS),
                ("LLp", "LLp.csv", DASHBOARD_ENVELOPE_HEADERS),
            ]
            if include_run_envelope_peaks:
                output_specs.append(
                    (
                        RUN_ENVELOPE_PEAK_FRAGMENT,
                        RUN_ENVELOPE_PEAK_FILENAME,
                        DASHBOARD_PEAK_HEADERS,
                    )
                )
            for measurement, filename, headers in output_specs:
                _cancel(check_cancel)
                output_path = output_dir / filename
                source_fragments = fragments_by_scope_measurement.get(
                    (scope.folder, measurement), []
                )
                peak_rows = (
                    _dashboard_peak_rows(source_fragments, check_cancel)
                    if measurement == RUN_ENVELOPE_PEAK_FRAGMENT
                    else None
                )
                row_count = (
                    len(peak_rows)
                    if peak_rows is not None
                    else sum(rows for _path, rows in source_fragments)
                )
                if measurement == RUN_ENVELOPE_PEAK_FRAGMENT and not row_count:
                    peak_rows_unavailable = True
                    continue
                if measurement == RUN_ENVELOPE_PEAK_FRAGMENT and output_path.exists():
                    ownership_record = _managed_run_peak_output_record(
                        project_root, scope.folder
                    )
                    if ownership_record is None:
                        peak_output_preserved = True
                        continue
                    if _file_manifest_entry(project_root, output_path) != ownership_record:
                        peak_output_preserved = True
                        _log(
                            log,
                            f"Preserving existing run-envelope peaks because its "
                            f"fingerprint no longer matches the manifest: "
                            f"{scope.folder} | {output_path.name}.",
                        )
                        continue
                with tempfile.NamedTemporaryFile(
                    mode="w+b",
                    prefix=f".{measurement}.",
                    suffix=".tmp",
                    dir=output_dir,
                    delete=False,
                ) as stream:
                    temp_path = Path(stream.name)
                    staged.append((temp_path, output_path, row_count))
                    if measurement == RUN_ENVELOPE_PEAK_FRAGMENT:
                        with gzip.GzipFile(
                            fileobj=stream,
                            mode="wb",
                            compresslevel=6,
                            mtime=0,
                        ) as compressed:
                            text_stream = io.TextIOWrapper(
                                compressed,
                                encoding="utf-8",
                                newline="",
                            )
                            try:
                                writer = csv.DictWriter(
                                    text_stream,
                                    fieldnames=headers,
                                    lineterminator="\n",
                                )
                                writer.writeheader()
                                for row in peak_rows or []:
                                    _cancel(check_cancel)
                                    writer.writerow(
                                        {
                                            column: "" if row[column] is None else row[column]
                                            for column in headers
                                        }
                                    )
                                text_stream.flush()
                            finally:
                                text_stream.detach()
                    else:
                        stream.write((",".join(headers) + "\n").encode("utf-8"))
                        for fragment_path, _rows in source_fragments:
                            _copy_dashboard_csv_fragment(
                                fragment_path, stream, check_cancel
                            )

            for temp_path, output_path, row_count in staged:
                os.replace(temp_path, output_path)
                outputs.append(output_path)
                _log(
                    log,
                    f"Envelope dashboard CSV saved: {scope.folder} | "
                    f"{output_path.name} | rows={row_count}",
                )
        finally:
            for temp_path, _output_path, _row_count in staged:
                temp_path.unlink(missing_ok=True)
        if peak_rows_unavailable or peak_output_preserved or invalidate_missing_run_envelope_peaks:
            peak_path = output_dir / RUN_ENVELOPE_PEAK_FILENAME
            had_existing_peak = peak_path.exists()
            removed = _remove_managed_run_peak_output(project_root, scope.folder, log)
            if had_existing_peak and removed is None:
                _log(
                    log,
                    f"Could not invalidate prior generated run-envelope peaks: "
                    f"{scope.folder} | {peak_path.name} remains in place.",
                )
            elif (
                had_existing_peak
                and not removed
                and peak_path.exists()
                and not peak_output_preserved
            ):
                _log(
                    log,
                    f"Existing run-envelope peak file preserved because current "
                    f"ownership could not be verified: {scope.folder} | {peak_path.name}.",
                )
            if peak_rows_unavailable:
                _log(
                    log,
                    f"Envelope dashboard peaks not generated for scope '{scope.folder}': "
                    "no usable ranked LGp/LLp metrics remain. LGp.csv and LLp.csv "
                    "were still written.",
                )
            if peak_output_preserved:
                _log(
                    log,
                    f"Envelope dashboard peaks not written for scope '{scope.folder}': "
                    f"{RUN_ENVELOPE_PEAK_FILENAME} already exists and is not an "
                    "unchanged manifest-owned output. It was preserved; LGp.csv "
                    "and LLp.csv were still written.",
                )
            if peak_status_by_scope is not None:
                peak_status_by_scope[scope.folder] = (
                    "cleanup_failed"
                    if removed is None
                    else (
                        "preserved_unmanaged"
                        if peak_path.exists() and not removed
                        else (
                            "no_eligible_peaks"
                            if peak_rows_unavailable
                            else "unsupported_grid"
                        )
                    )
                )
        elif include_run_envelope_peaks and peak_status_by_scope is not None:
            peak_status_by_scope[scope.folder] = "written"
    return outputs


def _sustained_results_for_scope(
    rows: list[dict[str, Any]],
    scope_folder: str,
    voltage: str,
    duration_s: float,
    df_stat: pd.DataFrame,
    limits: sustained_sdpf.SDPFVoltageLimits,
    signature: str,
    required_cycles: int,
) -> list[sustained_sdpf.SustainedSDPFResult]:
    fault_types = _fault_types_by_case_run(df_stat)

    grouped: dict[tuple[str, int, str], list[sustained_sdpf.PhaseStressResult]] = {}
    results: list[sustained_sdpf.SustainedSDPFResult] = []
    for row in rows:
        raw_result = row.get("result") if isinstance(row, dict) else None
        if isinstance(raw_result, dict):
            try:
                worker_result = sustained_sdpf.SustainedSDPFResult.from_dict(raw_result)
            except (KeyError, TypeError, ValueError):
                continue
            results.append(
                replace(
                    worker_result,
                    scope_folder=scope_folder,
                    voltage=str(voltage),
                    fault_type=fault_types.get(
                        (worker_result.case.strip().casefold(), worker_result.run),
                        "",
                    ),
                    signature=signature,
                )
            )
            continue
        try:
            phase_result = sustained_sdpf.PhaseStressResult.from_dict(row)
            key = (str(row["case"]), int(row["run"]), str(row["mm_name"]))
        except (KeyError, TypeError, ValueError):
            continue
        # The worker used the same per-voltage limit object; reject malformed rows
        # rather than silently replacing a missing source value.
        expected_rms = limits.rms(phase_result.measurement)
        if abs(phase_result.sdpf_rms_kv - expected_rms) > 1e-9:
            continue
        grouped.setdefault(key, []).append(phase_result)

    for (case, run, mm_name), phase_rows in grouped.items():
        result = sustained_sdpf.classify_rows(
            scope_folder,
            voltage,
            case,
            run,
            mm_name,
            phase_rows,
            duration_s,
            fault_types.get((case.strip().casefold(), run), ""),
            signature,
            cycle_coverage=required_cycles,
        )
        if result is not None:
            results.append(result)
    return results


def _sustained_source_manifest(
    project_root: Path,
    inf_paths: list[Path],
    static_files: list[dict[str, Any]] | None = None,
    source_inventory: _SourceFileInventory | None = None,
) -> list[dict[str, Any]]:
    """Collect Sustained SDPF source metadata once per scope.

    The same run inventory is used for every voltage level.  Keeping this
    walk outside the voltage loop avoids repeated directory scans and makes
    the persisted manifest portable within the project folder.
    """
    candidates: list[Path] = []
    if static_files is None:
        candidates.extend(
            [
                *sorted(project_root.glob("Input_Data_PSCAD*.xlsx")),
                project_root / "PSCAD_log.txt",
                project_root / "Plots" / ".plottool_v3" / "limits.json",
            ]
        )
    candidates.extend(inf_paths)

    # The source directory is the smallest stable scope we can persist.  The
    # compact result stores these directories plus one fingerprint instead of
    # retaining every raw-file metadata triple.
    if source_inventory is not None:
        for directory in dict.fromkeys(path.parent for path in inf_paths):
            candidates.extend(source_inventory.directory_paths(directory))
    else:
        for directory in dict.fromkeys(path.parent for path in inf_paths):
            try:
                outputs = sorted(directory.glob("*.inf"))
                outputs.extend(sorted(directory.glob("*.out")))
            except OSError:
                outputs = []
            candidates.extend(outputs)

    root_path = Path(project_root)
    files: list[dict[str, Any]] = [dict(entry) for entry in (static_files or [])]
    for path in dict.fromkeys(candidates):
        files.append(
            source_inventory.record(path, root_path)
            if source_inventory is not None
            else _file_manifest_entry(root_path, path)
        )
    return files


def _sustained_signature(
    project_root: Path,
    scope_folder: str,
    voltage: str,
    inf_paths: list[Path],
    settings: sustained_sdpf.SustainedSDPFSettings,
    limits: sustained_sdpf.SDPFVoltageLimits,
    frequency: float | None,
    exclusion_matcher: ExclusionMatcher,
    high_voltage_include_overrides: set[tuple[str, str, int, str]],
    source_files: list[dict[str, Any]] | None = None,
    pni_case_mode: bool = False,
) -> tuple[str, dict[str, Any]]:
    case_names: list[str] = []
    for inf_path in inf_paths:
        try:
            case_name, _run_number = case_run_from_inf_path(
                inf_path,
                pni_case_mode=pni_case_mode,
            )
            if case_name not in case_names:
                case_names.append(case_name)
        except ValueError:
            pass
    files = (
        source_files
        if source_files is not None
        else _sustained_source_manifest(project_root, inf_paths)
    )
    rules = [rule.to_dict() if hasattr(rule, "to_dict") else repr(rule) for rule in exclusion_matcher.rules]
    inputs = {
        "version": sustained_sdpf.RESULT_VERSION,
        "scope": scope_folder,
        "voltage": str(voltage),
        "pni_case_mode": bool(pni_case_mode),
        "settings": settings.to_mapping(),
        "frequency": frequency,
        "limits": limits.to_dict(),
        "heatmap_case_names": case_names,
        "source_roots": sorted(
            {
                _relative_project_path(project_root, inf_path.parent)
                for inf_path in inf_paths
            }
        ),
        "exclusions": rules,
        "high_voltage_include_overrides": sorted(high_voltage_include_overrides),
        "files": files,
    }
    # File freshness is checked directly from the compact manifest.  Do not
    # hash the entire source list again for the per-result diagnostic signature.
    signature_payload = {key: value for key, value in inputs.items() if key != "files"}
    return sustained_sdpf.make_signature(signature_payload), inputs


def _scope_text(path: Path, *, pni_case_mode: bool = False) -> str:
    try:
        case, run = case_run_from_inf_path(
            path,
            pni_case_mode=pni_case_mode,
        )
    except ValueError:
        case, run = path.stem, ""
    return f"{case} {run} {path.parent.name} {path}".casefold()


def _path_matches_scope(
    path: Path,
    scope: ScopeEntry,
    *,
    pni_case_mode: bool = False,
) -> bool:
    if scope.mode == "full":
        return True
    tokens = [token.casefold() for token in scope.tokens]
    matched = any(
        token in _scope_text(path, pni_case_mode=pni_case_mode)
        for token in tokens
    )
    return matched if scope.mode == "include" else not matched


def _inf_inventory(
    case_root: Path,
    exclusion_matcher: ExclusionMatcher | None = None,
    *,
    pni_case_mode: bool = False,
) -> list[Path]:
    paths: list[Path] = []
    matcher = exclusion_matcher or ExclusionMatcher()
    for path in sorted(case_root.rglob("*.inf")):
        try:
            case, run = case_run_from_inf_path(
                path,
                pni_case_mode=pni_case_mode,
            )
        except ValueError:
            continue
        if matcher.excludes_run("", case, run):
            continue
        paths.append(path)
    return paths


def _selected_inf_paths(
    inf_inventory: Iterable[Path],
    scope: ScopeEntry,
    *,
    pni_case_mode: bool = False,
) -> list[Path]:
    return [
        path
        for path in inf_inventory
        if _path_matches_scope(path, scope, pni_case_mode=pni_case_mode)
    ]


def _worker_count(item_count: int, configured: int) -> int:
    if item_count <= 0:
        return 1
    return max(1, min(item_count, os.cpu_count() or 1, configured))


def _read_inf_descriptor_cache(
    inf_paths: list[Path],
    worker_count: int,
    check_cancel: CancelFn | None,
    log: LogFn | None = None,
) -> dict[Path, list[InfDescriptor]]:
    if not inf_paths:
        return {}

    workers = _worker_count(len(inf_paths), worker_count)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        hash_futures = {executor.submit(hash_inf_file, inf_path): inf_path for inf_path in inf_paths}
        paths_by_digest: dict[str, list[Path]] = {}
        for future in as_completed(hash_futures):
            _cancel(check_cancel)
            inf_path = hash_futures[future]
            paths_by_digest.setdefault(future.result(), []).append(inf_path)

        descriptor_cache: dict[Path, list[InfDescriptor]] = {}
        parse_futures = {
            executor.submit(parse_inf_descriptors, paths[0]): (digest, paths)
            for digest, paths in paths_by_digest.items()
        }
        for future in as_completed(parse_futures):
            _cancel(check_cancel)
            _digest, matching_paths = parse_futures[future]
            try:
                descriptors = future.result()
            except ValueError as exc:
                names = ", ".join(path.name for path in matching_paths[:3])
                extra = f" and {len(matching_paths) - 3} more" if len(matching_paths) > 3 else ""
                _log(log, f"Skipped invalid .inf layout: {names}{extra} | {exc}")
                continue
            for inf_path in matching_paths:
                descriptor_cache[inf_path] = descriptors
    return descriptor_cache


def _read_voltage_runs(
    inf_paths: list[Path],
    voltage_key: str,
    bus_prefix: str,
    bus_um: float,
    exclusion_matcher: ExclusionMatcher,
    worker_count: int,
    log: LogFn | None,
    check_cancel: CancelFn | None,
    high_voltage_include_overrides: set[tuple[str, str, int, str]] | None = None,
    high_voltage_limit_factor: float = HIGH_VOLTAGE_LIMIT_FACTOR,
    time_step: float = TIME_STEP,
    time_end: float = TIME_END,
    fallback_frequency: float = DEFAULT_ENVELOPE_FALLBACK_FREQUENCY,
    frequency_fallback: FrequencyFallbackFn | None = None,
    inf_descriptor_cache: dict[Path, list[InfDescriptor]] | None = None,
    executor: Executor | None = None,
    process_pool: bool = False,
    sustained_settings: sustained_sdpf.SustainedSDPFSettings | None = None,
    sustained_limits: sustained_sdpf.SDPFVoltageLimits | None = None,
    sustained_frequency: float | None = None,
    retain_high_voltage_buses: bool = False,
    progress: ProgressFn | None = None,
    pni_case_mode: bool = False,
) -> dict[Path, envelope_data_cache.RunData]:
    limit = high_voltage_limit_factor * bus_um * math.sqrt(2)
    run_data: dict[Path, envelope_data_cache.RunData] = {}

    if progress is not None:
        progress(0, len(inf_paths), f"Reading envelope source files: {voltage_key} kV")

    workers = _worker_count(len(inf_paths), worker_count)
    completed = 0
    owns_executor = executor is None
    if executor is None:
        executor = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {}
        for inf_path in inf_paths:
            _cancel(check_cancel)
            case_name, run = case_run_from_inf_path(
                inf_path,
                pni_case_mode=pni_case_mode,
            )
            if exclusion_matcher.excludes_run(voltage_key, case_name, run):
                run_data[inf_path] = ([], [])
                continue
            if process_pool:
                descriptors = (inf_descriptor_cache or {}).get(inf_path)
                if descriptors is not None:
                    descriptors = [
                        descriptor
                        for descriptor in descriptors
                        if descriptor.Group.startswith(bus_prefix)
                        and "p_" in descriptor.Description
                    ]
                future = executor.submit(
                    _read_run_entries_process,
                    inf_path,
                    limit,
                    voltage_key,
                    bus_prefix,
                    exclusion_matcher,
                    time_step,
                    time_end,
                    fallback_frequency,
                    descriptors,
                    high_voltage_include_overrides,
                    sustained_settings,
                    sustained_limits,
                    sustained_frequency,
                    retain_high_voltage_buses,
                    pni_case_mode,
                )
            else:
                future = executor.submit(
                    _read_run_entries,
                    inf_path,
                    limit,
                    voltage_key,
                    bus_prefix,
                    exclusion_matcher,
                    time_step,
                    time_end,
                    fallback_frequency,
                    frequency_fallback,
                    check_cancel,
                    inf_descriptor_cache,
                    high_voltage_include_overrides=high_voltage_include_overrides,
                    sustained_settings=sustained_settings,
                    sustained_limits=sustained_limits,
                    sustained_frequency=sustained_frequency,
                    retain_high_voltage_buses=retain_high_voltage_buses,
                    pni_case_mode=pni_case_mode,
                )
            futures[future] = inf_path
        completed = len(run_data)
        if progress is not None:
            progress(
                completed,
                len(inf_paths),
                f"Reading envelope source files: {voltage_key} kV",
            )
        if completed and not futures:
            _log(log, f"Envelope source files read: {bus_prefix} | {completed}/{len(inf_paths)}")
        for future in as_completed(futures):
            _cancel(check_cancel)
            inf_path = futures[future]
            try:
                result = future.result()
                if process_pool:
                    run_entries, run_exclusions, fallback_contexts = result
                    if frequency_fallback is not None:
                        for context in fallback_contexts:
                            frequency_fallback(context)
                else:
                    run_entries, run_exclusions = result
                    fallback_contexts = []
            except ValueError as exc:
                if "no results" not in str(exc).casefold():
                    raise
                run_entries, run_exclusions, fallback_contexts = [], [], []
            run_data[inf_path] = (run_entries, run_exclusions)
            completed += 1
            if completed == 1 or completed == len(inf_paths) or completed % 10 == 0:
                _log(log, f"Envelope source files read: {bus_prefix} | {completed}/{len(inf_paths)}")
            if progress is not None and (
                completed == len(inf_paths)
                or completed % max(1, len(inf_paths) // 100) == 0
            ):
                progress(
                    completed,
                    len(inf_paths),
                    f"Reading envelope source files: {voltage_key} kV",
                )
    except Exception:
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        if owns_executor:
            executor.shutdown(wait=True)

    return run_data


def _read_run_entries_process(
    inf_path: Path,
    limit: float,
    voltage_key: str,
    bus_prefix: str,
    exclusion_matcher: ExclusionMatcher,
    time_step: float,
    time_end: float,
    fallback_frequency: float,
    inf_descriptors: list[InfDescriptor] | None,
    high_voltage_include_overrides: set[tuple[str, str, int, str]] | None,
    sustained_settings: sustained_sdpf.SustainedSDPFSettings | None = None,
    sustained_limits: sustained_sdpf.SDPFVoltageLimits | None = None,
    sustained_frequency: float | None = None,
    retain_high_voltage_buses: bool = False,
    pni_case_mode: bool = False,
) -> tuple[
    list[tuple[str, pd.DataFrame | list[dict[str, Any]]]],
    list[dict[str, Any]],
    list[str],
]:
    fallback_contexts: list[str] = []
    entries, exclusions = _read_run_entries(
        inf_path,
        limit,
        voltage_key,
        bus_prefix,
        exclusion_matcher,
        time_step=time_step,
        time_end=time_end,
        fallback_frequency=fallback_frequency,
        frequency_fallback=fallback_contexts.append,
        inf_descriptor_cache=(
            {inf_path: inf_descriptors}
            if inf_descriptors is not None
            else None
        ),
        high_voltage_include_overrides=high_voltage_include_overrides,
        sustained_settings=sustained_settings,
        sustained_limits=sustained_limits,
        sustained_frequency=sustained_frequency,
        retain_high_voltage_buses=retain_high_voltage_buses,
        pni_case_mode=pni_case_mode,
    )
    return entries, exclusions, fallback_contexts


def _entries_for_inf_paths(
    inf_paths: list[Path],
    run_data: Mapping[Path, envelope_data_cache.RunData],
) -> tuple[list[tuple[str, pd.DataFrame]], list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[tuple[str, pd.DataFrame]] = []
    high_voltage: list[dict[str, Any]] = []
    sustained: list[dict[str, Any]] = []
    for inf_path in inf_paths:
        run_entries, run_exclusions = run_data.get(inf_path, ([], []))
        for measurement, value in run_entries:
            if measurement == SUSTAINED_ENTRY:
                sustained.extend(value)
            else:
                entries.append((measurement, value))
        high_voltage.extend(run_exclusions)
    return entries, high_voltage, sustained


def _filter_cached_run_data(
    run_data: Mapping[
        Path,
        envelope_data_cache.RunData,
    ],
    voltage_key: str,
    exclusion_matcher: ExclusionMatcher,
    high_voltage_include_overrides: set[tuple[str, str, int, str]],
    *,
    pni_case_mode: bool = False,
) -> dict[Path, envelope_data_cache.RunData]:
    """Apply current project exclusions to source-independent cached results."""
    filtered: dict[Path, envelope_data_cache.RunData] = {}
    for inf_path, (entries, detected_high_voltage) in run_data.items():
        case_name, run = case_run_from_inf_path(
            inf_path,
            pni_case_mode=pni_case_mode,
        )
        high_voltage: list[dict[str, Any]] = []
        for record in detected_high_voltage:
            bus = str(record.get("MM_name", ""))
            if exclusion_matcher.excludes(voltage_key, case_name, run, bus):
                continue
            key = _high_voltage_key(voltage_key, case_name, run, bus)
            if key is not None and key in high_voltage_include_overrides:
                continue
            high_voltage.append(dict(record))
        high_voltage_buses = {
            str(record.get("MM_name", "")).casefold()
            for record in high_voltage
        }

        filtered_entries: list[tuple[str, pd.DataFrame | list[dict[str, Any]]]] = []
        for measurement, value in entries:
            if measurement == SUSTAINED_ENTRY:
                if not isinstance(value, list):
                    continue
                sustained_rows: list[dict[str, Any]] = []
                for row in value:
                    if not isinstance(row, dict):
                        continue
                    result = row.get("result")
                    result_mapping = result if isinstance(result, dict) else row
                    bus = str(result_mapping.get("mm_name", ""))
                    row_case = str(result_mapping.get("case", case_name))
                    try:
                        row_run = int(result_mapping.get("run", run))
                    except (TypeError, ValueError):
                        row_run = run
                    if exclusion_matcher.excludes(voltage_key, row_case, row_run, bus):
                        continue
                    if bus.casefold() in high_voltage_buses:
                        continue
                    sustained_rows.append(row)
                if sustained_rows:
                    filtered_entries.append((measurement, sustained_rows))
                continue
            if not isinstance(value, pd.DataFrame) or value.empty:
                continue
            bus = str(value["MM_name"].iloc[0]) if "MM_name" in value.columns else ""
            if exclusion_matcher.excludes(voltage_key, case_name, run, bus):
                continue
            if bus.casefold() in high_voltage_buses:
                continue
            filtered_entries.append((measurement, value))
        filtered[inf_path] = (filtered_entries, high_voltage)
    return filtered


def _read_run_entries(
    inf_path: Path,
    limit: float,
    voltage_key: str,
    bus_prefix: str,
    exclusion_matcher: ExclusionMatcher,
    time_step: float = TIME_STEP,
    time_end: float = TIME_END,
    fallback_frequency: float = DEFAULT_ENVELOPE_FALLBACK_FREQUENCY,
    frequency_fallback: FrequencyFallbackFn | None = None,
    check_cancel: CancelFn | None = None,
    inf_descriptor_cache: dict[Path, list[InfDescriptor]] | None = None,
    high_voltage_include_overrides: set[tuple[str, str, int, str]] | None = None,
    sustained_settings: sustained_sdpf.SustainedSDPFSettings | None = None,
    sustained_limits: sustained_sdpf.SDPFVoltageLimits | None = None,
    sustained_frequency: float | None = None,
    retain_high_voltage_buses: bool = False,
    pni_case_mode: bool = False,
) -> envelope_data_cache.RunData:
    _cancel(check_cancel)
    case_name, run = case_run_from_inf_path(
        inf_path,
        pni_case_mode=pni_case_mode,
    )
    if inf_descriptor_cache is None or inf_path not in inf_descriptor_cache:
        df_desc = _parse_inf(
            inf_path,
            bus_prefix,
            voltage_key,
            case_name,
            run,
            exclusion_matcher,
        )
    else:
        df_desc = _filter_inf_descriptors(
            inf_descriptor_cache[inf_path],
            bus_prefix,
            voltage_key,
            case_name,
            run,
            exclusion_matcher,
        )
    _cancel(check_cancel)
    out_cache = _read_out_files(df_desc, inf_path, check_cancel)
    candidates: list[tuple[str, str, _BusWaveforms]] = []
    high_voltage: list[dict[str, Any]] = []

    for measurement in ("LGp", "LLp"):
        _cancel(check_cancel)
        df_meas = df_desc[df_desc["Description"].str.contains(measurement, na=False)]
        for bus in df_meas["Group"].unique():
            _cancel(check_cancel)
            df_bus = df_meas[df_meas["Group"] == bus]
            waveforms, exclusions = _read_bus_waveforms(
                df_bus,
                bus,
                out_cache,
                inf_path,
                limit,
                case_name,
                run,
                measurement,
                check_cancel,
            )
            if waveforms is not None:
                candidates.append((measurement, bus, waveforms))
            key = _high_voltage_key(voltage_key, case_name, run, bus)
            if key not in (high_voltage_include_overrides or set()):
                high_voltage.extend(exclusions)

    entries: list[tuple[str, pd.DataFrame]] = []
    high_voltage_buses = {str(record["MM_name"]) for record in high_voltage}
    sustained_rows: list[dict[str, Any]] = []
    for measurement, bus, waveforms in candidates:
        _cancel(check_cancel)
        if not retain_high_voltage_buses and bus in high_voltage_buses:
            continue
        envelope_df = _apply_bus_waveforms(
            waveforms,
            time_step,
            time_end,
            fallback_frequency,
            frequency_fallback,
            check_cancel,
        )
        if envelope_df is None:
            continue
        envelope_df["MM_name"] = bus
        envelope_df["Case"] = f"{case_name}-{run}"
        entries.append((measurement, envelope_df))

        if sustained_settings is not None and sustained_settings.enabled and sustained_limits is not None:
            assessment_frequency = sustained_frequency or fallback_frequency
            phase_results = sustained_sdpf.analyze_bus_phase_results(
                measurement,
                waveforms.times,
                waveforms.values,
                waveforms.signals,
                sustained_limits,
                sustained_settings.effective_duration(assessment_frequency),
                assessment_frequency,
            )
            bus_result = sustained_sdpf.classify_rows(
                "",
                voltage_key,
                case_name,
                run,
                bus,
                phase_results,
                sustained_settings.effective_duration(sustained_frequency or fallback_frequency),
                cycle_coverage=sustained_settings.required_cycles(assessment_frequency),
            )
            if bus_result is not None:
                # Select the worst fixed phase in the worker so only compact
                # per-bus metadata crosses the process boundary.
                sustained_rows.append({"result": bus_result.to_dict()})

    if sustained_rows:
        entries.append((SUSTAINED_ENTRY, sustained_rows))

    return entries, high_voltage


def _parse_inf(
    inf_path: Path,
    bus_prefix: str,
    voltage_key: str = "",
    case_name: str = "",
    run: int = 0,
    exclusion_matcher: ExclusionMatcher | None = None,
) -> pd.DataFrame:
    try:
        descriptors = parse_inf_descriptors(inf_path)
    except ValueError as exc:
        raise ValueError("There are no results in your data") from exc
    return _filter_inf_descriptors(
        descriptors,
        bus_prefix,
        voltage_key,
        case_name,
        run,
        exclusion_matcher,
    )


def _filter_inf_descriptors(
    descriptors: list[InfDescriptor],
    bus_prefix: str,
    voltage_key: str = "",
    case_name: str = "",
    run: int = 0,
    exclusion_matcher: ExclusionMatcher | None = None,
) -> pd.DataFrame:
    matcher = exclusion_matcher or ExclusionMatcher()
    records = [
        {"PGB": descriptor.PGB, "Description": descriptor.Description, "Group": descriptor.Group}
        for descriptor in descriptors
        if descriptor.Group.startswith(bus_prefix)
        and "p_" in descriptor.Description
        and not matcher.excludes(voltage_key, case_name, run, descriptor.Group)
    ]
    df_desc = pd.DataFrame(
        records,
        index=[int(record["PGB"]) - 1 for record in records],
        columns=["PGB", "Description", "Group"],
    )
    if df_desc.empty:
        raise ValueError("There are no results in your data")
    return df_desc


def _read_out_files(
    df_desc: pd.DataFrame,
    inf_path: Path,
    check_cancel: CancelFn | None = None,
) -> dict[Path, OutFileData]:
    file_col_map: dict[Path, set[int]] = {}
    for phase_index in df_desc.index:
        _cancel(check_cancel)
        out_path, col_number = out_file_for_pgb(inf_path, int(phase_index) + 1)
        file_col_map.setdefault(out_path, set()).add(col_number)

    out_cache: dict[Path, OutFileData] = {}
    for out_path, cols in file_col_map.items():
        _cancel(check_cancel)
        read_cols = sorted([0, *cols])
        columns = load_out_columns(out_path, read_cols, check_cancel)
        time_values = np.round(columns[0], 6)
        out_cache[out_path] = (
            time_values,
            {
                column: columns[column]
                for column in read_cols[1:]
            },
        )
        _cancel(check_cancel)
    return out_cache


def _read_bus_waveforms(
    df_bus: pd.DataFrame,
    bus: str,
    out_cache: dict[Path, OutFileData],
    inf_path: Path,
    limit: float,
    case_name: str,
    run: int,
    measurement: str,
    check_cancel: CancelFn | None = None,
) -> tuple[_BusWaveforms | None, list[dict[str, Any]]]:
    times: list[np.ndarray] = []
    values: list[np.ndarray] = []
    absolute_values: list[np.ndarray] = []
    signals: list[str] = []
    exclusions: list[dict[str, Any]] = []
    for phase_index in df_bus.index:
        _cancel(check_cancel)
        signal = bus + "-" + str(df_bus.loc[phase_index, "Description"]).replace("MM_", "")
        out_path, col_number = out_file_for_pgb(inf_path, int(phase_index) + 1)
        time_values, columns = out_cache[out_path]
        phase_values = columns[col_number]
        phase_absolute_values = np.abs(phase_values)
        times.append(time_values)
        values.append(phase_values)
        absolute_values.append(phase_absolute_values)
        signals.append(signal)

        over_limit = phase_absolute_values > limit
        if over_limit.any():
            exclusions.append(
                {
                    "Case": case_name,
                    "Run": int(run),
                    "MM_name": bus,
                    "Measurement": measurement,
                    "Signal": signal,
                    "File": out_path.name,
                    "Excluded_values": int(over_limit.sum()),
                    "Max_abs": float(phase_absolute_values[over_limit].max()),
                    "Limit": limit,
                }
            )

    if not values:
        return None, exclusions
    context = f"{case_name} run {run} | {bus} | {measurement}"
    return _BusWaveforms(times, values, absolute_values, signals, context), exclusions


def _apply_bus_waveforms(
    waveforms: _BusWaveforms,
    time_step: float,
    time_end: float,
    fallback_frequency: float,
    frequency_fallback: FrequencyFallbackFn | None = None,
    check_cancel: CancelFn | None = None,
) -> pd.DataFrame | None:
    _cancel(check_cancel)
    if _arrays_share_timebase(waveforms.times):
        envelope = _apply_envelope_arrays(
            waveforms.times[0],
            waveforms.values,
            time_step,
            time_end,
            fallback_frequency,
            waveforms.context,
            frequency_fallback,
            absolute_phase_values=waveforms.absolute_values,
        )
        _cancel(check_cancel)
        return envelope
    envelope = _apply_envelope(
        _phase_dataframe_from_arrays(
            waveforms.times,
            waveforms.values,
            waveforms.signals,
        ),
        time_step,
        time_end,
        fallback_frequency,
        waveforms.context,
        frequency_fallback,
    )
    _cancel(check_cancel)
    return envelope


def _arrays_share_timebase(times: list[np.ndarray]) -> bool:
    first = times[0]
    return all(time_values.shape == first.shape and np.array_equal(time_values, first) for time_values in times[1:])


def _phase_dataframe_from_arrays(
    times: list[np.ndarray],
    values: list[np.ndarray],
    signals: list[str],
) -> pd.DataFrame:
    output = pd.DataFrame({"Time (s)": times[0], signals[0]: values[0]})
    for time_values, phase_values, signal in zip(times[1:], values[1:], signals[1:]):
        phase_df = pd.DataFrame({"Time (s)": time_values, signal: phase_values})
        output = pd.merge(output, phase_df, on="Time (s)", how="outer")
    return output


def _apply_envelope_arrays(
    time_values: np.ndarray,
    phase_values: list[np.ndarray],
    time_step: float,
    time_end: float,
    fallback_frequency: float = DEFAULT_ENVELOPE_FALLBACK_FREQUENCY,
    frequency_context: str = "",
    frequency_fallback: FrequencyFallbackFn | None = None,
    absolute_phase_values: list[np.ndarray] | None = None,
) -> pd.DataFrame | None:
    dt = round(float(np.median(np.diff(time_values))), 6)
    if not np.isfinite(dt) or dt <= 0:
        return None

    detected_freq = _detect_frequency_from_arrays(
        time_values,
        phase_values,
        fallback_frequency,
        frequency_context,
        frequency_fallback,
    )

    window_size = max(1, int((1 / (2 * detected_freq)) / dt))
    new_time = _bounded_time_grid([time_values], time_step, time_end)
    interpolated = {}
    for index, values in enumerate(phase_values):
        abs_values = (
            absolute_phase_values[index]
            if absolute_phase_values is not None
            else np.abs(values)
        )
        if np.nanmax(abs_values) < 1e-4:
            continue
        rolling_values = (
            pd.Series(abs_values, index=time_values)
            .rolling(window=window_size, min_periods=1, center=True)
            .max()
            .to_numpy(dtype=float)
        )
        interpolated["Max_" + chr(65 + index)] = np.interp(
            new_time,
            time_values,
            rolling_values,
            left=rolling_values[0],
            right=np.nan,
        )
    if not interpolated:
        return None
    output = pd.DataFrame(interpolated, index=new_time)
    output.index.name = "Time (s)"
    return output


def _apply_envelope(
    df: pd.DataFrame,
    time_step: float = TIME_STEP,
    time_end: float = TIME_END,
    fallback_frequency: float = DEFAULT_ENVELOPE_FALLBACK_FREQUENCY,
    frequency_context: str = "",
    frequency_fallback: FrequencyFallbackFn | None = None,
) -> pd.DataFrame | None:
    df = df.copy()
    df.set_index("Time (s)", inplace=True)
    dt = round(df.index.to_series().diff().median(), 6)
    if not np.isfinite(dt) or dt <= 0:
        return None

    phase_cols = list(df.columns)
    max_phase_cols = {col: "Max_" + chr(65 + i) for i, col in enumerate(phase_cols)}
    detected_freq = _detect_frequency_from_arrays(
        df.index.to_numpy(dtype=float),
        [df[col].to_numpy(dtype=float) for col in phase_cols],
        fallback_frequency,
        frequency_context,
        frequency_fallback,
    )

    window_size = max(1, int((1 / (2 * detected_freq)) / dt))
    drop_cols = []
    for col in phase_cols:
        maximum = df[col].abs().max()
        if not np.isfinite(maximum) or maximum < 1e-4:
            drop_cols.append(col)
            continue
        df.loc[:, col] = df[col].abs().rolling(window=window_size, min_periods=1, center=True).max()
    df.drop(columns=drop_cols, inplace=True)
    if df.empty:
        return None

    valid_times = [
        df.index.to_numpy(dtype=float)[np.isfinite(df[col].to_numpy(dtype=float))]
        for col in df.columns
    ]
    new_time = _bounded_time_grid(valid_times, time_step, time_end)
    interpolated = {}
    for col in df.columns:
        x = df.index.to_numpy(dtype=float)
        y = df[col].to_numpy(dtype=float)
        finite = np.isfinite(x) & np.isfinite(y)
        valid_x = x[finite]
        valid_y = y[finite]
        interpolated[max_phase_cols[col]] = np.interp(
            new_time,
            valid_x,
            valid_y,
            left=valid_y[0],
            right=np.nan,
        )
    output = pd.DataFrame(interpolated, index=new_time)
    output.index.name = "Time (s)"
    return output


def _bounded_time_grid(
    time_arrays: Iterable[np.ndarray],
    time_step: float,
    requested_end: float,
) -> np.ndarray:
    available_ends = [
        float(np.max(finite))
        for values in time_arrays
        if len(finite := np.asarray(values, dtype=float)[np.isfinite(values)])
    ]
    if not available_ends:
        return np.array([], dtype=float)
    effective_end = min(float(requested_end), min(available_ends))
    return np.round(np.arange(0.0, max(0.0, effective_end), time_step), 6)


def _detect_frequency_from_arrays(
    time_values: np.ndarray,
    phase_values: list[np.ndarray],
    fallback_frequency: float,
    frequency_context: str = "",
    frequency_fallback: FrequencyFallbackFn | None = None,
) -> float:
    for values in phase_values:
        if np.nanmax(np.abs(values)) < 1e-4:
            continue
        zero_crossings = np.where(np.diff(np.sign(values)))[0]
        if len(zero_crossings) < 4:
            continue
        detected = round(1 / (2 * np.diff(time_values[zero_crossings[:4]]).mean()), 0)
        if np.isfinite(detected) and detected > 0:
            return float(detected)
    if frequency_fallback is not None:
        frequency_fallback(frequency_context)
    return fallback_frequency


def _final_envelope(
    source_dfs: list[pd.DataFrame],
    df_stat: pd.DataFrame,
    time_step: float = TIME_STEP,
) -> pd.DataFrame:
    if not source_dfs:
        return pd.DataFrame(columns=ENVELOPE_HEADERS)
    merged = _reduce_merge(source_dfs, time_step)
    merged = _map_fault_types_phase(merged, df_stat)
    return _organize_phase_columns(merged)


def _reduce_merge(source_dfs: list[pd.DataFrame], time_step: float = TIME_STEP) -> pd.DataFrame:
    phase_suffixes = list(
        dict.fromkeys(
            suffix
            for source_df in source_dfs
            for suffix in _phase_suffixes(source_df)
        )
    )
    row_count = max(len(source_df) for source_df in source_dfs)
    output = pd.DataFrame({"Time (s)": np.round(np.arange(row_count) * time_step, 6)})
    run_columns: dict[str, pd.Series] = {}

    for suffix in phase_suffixes:
        max_col = f"Max_{suffix}"
        max_arrays: list[np.ndarray] = []
        mm_arrays: list[np.ndarray] = []
        case_arrays: list[np.ndarray] = []
        for source_df in source_dfs:
            if max_col not in source_df.columns:
                continue
            values = source_df[max_col].to_numpy(dtype=float)
            order = np.argsort(np.where(np.isnan(values), -np.inf, values), kind="stable")[::-1]
            max_arrays.append(values[order])
            mm_arrays.append(source_df["MM_name"].to_numpy(dtype=object)[order])
            case_arrays.append(source_df["Case"].to_numpy(dtype=object)[order])

        max_matrix = np.full((row_count, len(max_arrays)), np.nan, dtype=float)
        mm_matrix = np.full((row_count, len(mm_arrays)), np.nan, dtype=object)
        case_matrix = np.full((row_count, len(case_arrays)), np.nan, dtype=object)
        for index, values in enumerate(max_arrays):
            max_matrix[: len(values), index] = values
            mm_matrix[: len(values), index] = mm_arrays[index]
            case_matrix[: len(values), index] = case_arrays[index]

        comparable = np.where(np.isnan(max_matrix), -np.inf, max_matrix)
        source_indices = comparable.argmax(axis=1)
        row_indices = np.arange(row_count)
        max_values = comparable[row_indices, source_indices]
        max_values[max_values == -np.inf] = np.nan
        output[max_col] = np.round(max_values, 1)
        output[f"MM_name_{suffix}"] = mm_matrix[row_indices, source_indices]
        selected_cases = pd.Series(case_matrix[row_indices, source_indices], dtype=object)
        parts = selected_cases.astype(str).str.rsplit("-", n=1, expand=True)
        output[f"Case_{suffix}"] = parts[0].replace("nan", np.nan)
        run_columns[f"Run_{suffix}"] = pd.to_numeric(parts[1] if parts.shape[1] > 1 else np.nan, errors="coerce")
    for column, values in run_columns.items():
        output[column] = values
    return output


def _phase_suffixes(df: pd.DataFrame) -> list[str]:
    return list(dict.fromkeys(col.replace("Max_", "") for col in df.columns if str(col).startswith("Max_")))


def _map_fault_types_phase(df: pd.DataFrame, df_stat: pd.DataFrame) -> pd.DataFrame:
    fault_types = _fault_types_by_case_run(df_stat)
    for suffix in _phase_suffixes(df):
        case_col = f"Case_{suffix}"
        run_col = f"Run_{suffix}"
        fault_col = f"Fault_type_{suffix}"
        case_values = df[case_col]
        run_values = pd.to_numeric(df[run_col], errors="coerce")
        df[fault_col] = [
            fault_types.get((str(case).strip().casefold(), int(run)), np.nan)
            if pd.notna(case) and pd.notna(run) and float(run).is_integer()
            else np.nan
            for case, run in zip(case_values, run_values)
        ]
    return df


def _organize_phase_columns(df: pd.DataFrame) -> pd.DataFrame:
    for col in ENVELOPE_HEADERS:
        if col not in df.columns:
            df[col] = np.nan
    max_cols = ["Max_A", "Max_B", "Max_C"]
    df["Max_all"] = df[max_cols].max(axis=1, skipna=True)
    max_idx = df[max_cols].fillna(-np.inf).to_numpy().argmax(axis=1)
    row_indices = np.arange(len(df))
    for target, sources in (
        ("Case_all", ["Case_A", "Case_B", "Case_C"]),
        ("Run_all", ["Run_A", "Run_B", "Run_C"]),
        ("Fault_type_all", ["Fault_type_A", "Fault_type_B", "Fault_type_C"]),
        ("MM_name_all", ["MM_name_A", "MM_name_B", "MM_name_C"]),
    ):
        df[target] = df[sources].to_numpy(dtype=object)[row_indices, max_idx]
    return df[ENVELOPE_HEADERS]


def _statistic_files(project_root: Path) -> list[Path]:
    return sorted((project_root / "Case_folder").rglob("Statistic*.out"))


def _statistic_case_name(path: Path, pni_case_mode: bool) -> str:
    if pni_case_mode:
        case_name = pni_case_name_from_path(path)
        if case_name:
            return case_name
    return path.parent.name.split(".")[0]


def _read_stat_file_legacy(
    path: Path,
    pni_case_mode: bool = False,
) -> pd.DataFrame:
    case_name = _statistic_case_name(path, pni_case_mode)
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            first_line = _statistic_line_field(next(handle, ""))
    except OSError:
        first_line = ""
    if "Run#" in first_line.split():
        raw = pd.read_csv(path, header=0, sep=r"\s+", engine="python")
        if "Run#" not in raw.columns:
            return pd.DataFrame(columns=["Case", "Run#", "Fault_type"])
        raw["Run#"] = pd.to_numeric(raw["Run#"], errors="coerce")
        raw.dropna(subset=["Run#"], inplace=True)
        raw.insert(0, "Case", case_name)
        return _map_faults(raw)
    raw = pd.read_csv(path, skiprows=[0], header=None, sep=" +Output+ ", engine="python")
    raw.reset_index(drop=True, inplace=True)
    raw[0] = raw[0].str.replace("Run #", "Run#", regex=False)
    summary_rows = raw[raw[0].str.startswith("Statistical Summary", na=False)].index
    last_row = int(summary_rows[0]) - 1 if len(summary_rows) else len(raw) - 1
    split = raw.iloc[0:last_row + 1, 0].str.split(" +", expand=True)
    if split.empty:
        return pd.DataFrame(columns=["Case", "Run#", "Fault_type"])
    df_stat = pd.DataFrame(split.values[1:], columns=split.iloc[0])
    df_stat = df_stat.apply(pd.to_numeric, errors="coerce")
    df_stat.dropna(subset=["Run#"], inplace=True)
    df_stat.insert(0, "Case", case_name)
    return _map_faults(df_stat)


def _statistic_line_field(line: str) -> str:
    if "Output" in line:
        line = _STATISTIC_OUTPUT_SEPARATOR.split(line, maxsplit=1)[0]
    return line.replace("Run #", "Run#")


def _read_stat_file_numpy(
    path: Path,
    pni_case_mode: bool = False,
) -> pd.DataFrame | None:
    """Read a standard PSCAD statistic table through NumPy's text parser.

    ``None`` means that the file does not match the normal numeric table
    shape.  The caller then uses the legacy pandas parser, preserving support
    for older or unusual PSCAD output variants.
    """
    case_name = _statistic_case_name(path, pni_case_mode)
    try:
        with path.open("r") as handle:
            first_line = next(handle, None)
            if first_line is None:
                return None
            first_header = _statistic_line_field(first_line).split()
            if (
                len(set(first_header)) == len(first_header)
                and "Run#" in first_header
                and "Fault_type" in first_header
            ):
                header_line = first_line
            else:
                header_line = next(handle, None)
            if header_line is None:
                return None
            header = _statistic_line_field(header_line).split()
            if (
                not header
                or len(set(header)) != len(header)
                or "Run#" not in header
                or "Fault_type" not in header
            ):
                return None

            integer_flags = [True] * len(header)

            def numeric_lines():
                for line in handle:
                    field = _statistic_line_field(line)
                    if field.startswith("Statistical Summary"):
                        break
                    if not field.strip():
                        continue
                    # The legacy ``str.split(" +")`` parser does not treat
                    # tabs as separators.  Delegate such files to pandas so
                    # their existing behavior remains unchanged.
                    if "\t" in field:
                        raise ValueError("unsupported tab-separated statistic row")
                    tokens = field.split()
                    if len(tokens) != len(header):
                        raise ValueError("inconsistent statistic row width")
                    for index, token in enumerate(tokens):
                        if not _STATISTIC_INTEGER_TOKEN.fullmatch(token):
                            integer_flags[index] = False
                    yield field

            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                values = np.loadtxt(numeric_lines(), dtype=np.float64, ndmin=2)
    except (OSError, UnicodeError, TypeError, ValueError, IndexError):
        return None

    if values.size == 0 or values.shape[1] != len(header):
        return None

    df_stat = pd.DataFrame(values, columns=header)
    # Preserve the column-index metadata produced by the legacy split-based
    # parser so downstream equality and serialization behavior stay stable.
    df_stat.columns.name = 0
    int_info = np.iinfo(np.int64)
    for index, column in enumerate(header):
        values_for_column = values[:, index]
        if (
            integer_flags[index]
            and np.isfinite(values_for_column).all()
            and (values_for_column >= int_info.min).all()
            and (values_for_column <= int_info.max).all()
        ):
            df_stat[column] = values_for_column.astype(np.int64)
    df_stat.dropna(subset=["Run#"], inplace=True)
    df_stat.insert(0, "Case", case_name)
    return _map_faults(df_stat)


def _read_stat_file(path: Path, pni_case_mode: bool = False) -> pd.DataFrame:
    parsed = _read_stat_file_numpy(path, pni_case_mode)
    return (
        parsed
        if parsed is not None
        else _read_stat_file_legacy(path, pni_case_mode)
    )


def _statistic_worker_count(file_count: int) -> int:
    if file_count < STATISTIC_POOL_THRESHOLD:
        return 1
    return max(1, min(MAX_STATISTIC_WORKERS, file_count, detected_logical_cpu_count()))


def _read_stat_files(
    project_root: Path,
    log: LogFn | None = None,
    pni_case_mode: bool = False,
) -> pd.DataFrame:
    paths = _statistic_files(project_root)
    workers = _statistic_worker_count(len(paths))
    _log(log, f"Statistic parser plan: files={len(paths)}; workers={workers}")
    if workers == 1:
        all_dfs = [_read_stat_file(path, pni_case_mode) for path in paths]
    else:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            all_dfs = list(
                executor.map(
                    _read_stat_file,
                    paths,
                    [pni_case_mode] * len(paths),
                )
            )
    if not all_dfs:
        return pd.DataFrame(columns=["Case", "Run#", "Fault_type"])
    result = pd.concat(all_dfs, ignore_index=True)
    if pni_case_mode and {"Case", "Run#"} <= set(result.columns):
        if "Fault_type" in result.columns:
            fault_types = _fault_types_by_case_run(result)
            for index, case, raw_run, raw_fault in result[
                ["Case", "Run#", "Fault_type"]
            ].itertuples(index=True, name=None):
                if pd.notna(raw_fault) and str(raw_fault).strip().casefold() not in {"", "nan"}:
                    continue
                case_key = str(case).strip().casefold() if pd.notna(case) else ""
                try:
                    run_value = float(raw_run)
                except (TypeError, ValueError):
                    continue
                if case_key and math.isfinite(run_value) and run_value.is_integer():
                    replacement = fault_types.get((case_key, int(run_value)))
                    if replacement:
                        result.at[index, "Fault_type"] = replacement
        return result.drop_duplicates(subset=["Case", "Run#"], keep="first")
    return result


def read_project_fault_types(
    project_root: str | Path,
    pni_case_mode: bool = False,
) -> dict[tuple[str, int], str]:
    """Read fault labels keyed by normalized logical case and run."""
    frame = _read_stat_files(Path(project_root), pni_case_mode=pni_case_mode)
    return {
        key: fault_type
        for key, fault_type in _fault_types_by_case_run(frame).items()
        if fault_type and fault_type.casefold() != "nan"
    }


def _fault_types_by_case_run(
    df_stat: pd.DataFrame,
) -> dict[tuple[str, int], str]:
    """Build a stable fault lookup keyed by case-insensitive logical case/run."""
    required = {"Case", "Run#", "Fault_type"}
    if df_stat.empty or not required <= set(df_stat.columns):
        return {}
    result: dict[tuple[str, int], str] = {}
    for case, raw_run, raw_fault in df_stat[["Case", "Run#", "Fault_type"]].itertuples(
        index=False,
        name=None,
    ):
        if pd.isna(case) or pd.isna(raw_run) or pd.isna(raw_fault):
            continue
        case_key = str(case).strip().casefold()
        if not case_key or case_key == "nan":
            continue
        try:
            run_value = float(raw_run)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(run_value) or not run_value.is_integer():
            continue
        fault_type = str(raw_fault).strip()
        if fault_type.casefold() == "nan":
            continue
        key = (case_key, int(run_value))
        if key not in result or (not result[key] and fault_type):
            result[key] = fault_type
    return result


def _map_faults(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if "Fault_type" in df.columns:
        def normalize(value):
            if value is None or pd.isna(value):
                return value
            if isinstance(value, str) and not value.strip():
                return value
            return normalize_fault_label(value, no_fault_label="None")

        df["Fault_type"] = df["Fault_type"].map(normalize)
    return df


def _nonconv_dataframe(records: Iterable[Any]) -> pd.DataFrame:
    """Convert the scanner's cached NonConv records without rereading files."""
    rows: list[dict[str, Any]] = []
    for record in records:
        if isinstance(record, dict):
            row = record
        else:
            row = {
                column.casefold(): getattr(record, column.casefold(), "")
                for column in NONCONV_COLUMNS
            }
        rows.append(
            {
                column: row.get(column, row.get(column.casefold(), ""))
                for column in NONCONV_COLUMNS
            }
        )
    if not rows:
        return pd.DataFrame(columns=NONCONV_COLUMNS)
    return (
        pd.DataFrame(rows, columns=NONCONV_COLUMNS)
        .drop_duplicates()
        .sort_values(by=["Case", "Run", "Source", "Signal"])
        .reset_index(drop=True)
    )


def _find_non_convergent_cases(
    case_root: Path,
    df_stat: pd.DataFrame,
    cb_iip_limit: float = NONCONV_CB_IIP_LIMIT,
    cb_iir_limit: float = NONCONV_CB_IIR_LIMIT,
    *,
    warnings: list[str] | None = None,
    worker_count: int | None = None,
    check_cancel: CancelFn | None = None,
    fault_types_by_case_run: dict[tuple[str, int], str] | None = None,
    pni_case_mode: bool = False,
) -> pd.DataFrame:
    paths = sorted(case_root.rglob("CB_*.out"))
    records: list[dict[str, Any]] = []
    results: dict[Path, tuple[list[dict[str, Any]], str | None]] = {}
    if worker_count is not None and worker_count > 1 and len(paths) > 1:
        workers = _worker_count(len(paths), worker_count)
        with ProcessPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    _read_non_convergent_file,
                    path,
                    cb_iip_limit,
                    cb_iir_limit,
                    pni_case_mode,
                ): path
                for path in paths
            }
            for future in as_completed(futures):
                _cancel(check_cancel)
                results[futures[future]] = future.result()
    else:
        for path in paths:
            _cancel(check_cancel)
            results[path] = _read_non_convergent_file(
                path,
                cb_iip_limit,
                cb_iir_limit,
                pni_case_mode,
            )

    for path in paths:
        _cancel(check_cancel)
        file_records, warning = results[path]
        records.extend(file_records)
        if warning and warnings is not None:
            warnings.append(warning)
    if not records:
        return pd.DataFrame(columns=NONCONV_COLUMNS)
    df_nonconv = pd.DataFrame(records).drop_duplicates()
    if fault_types_by_case_run is None:
        df_nonconv = _map_exclusion_fault_types(df_nonconv, df_stat, NONCONV_COLUMNS)
    else:
        cases = df_nonconv["Case"].fillna("").astype(str).str.strip().str.casefold()
        runs = pd.to_numeric(df_nonconv["Run"], errors="coerce")
        df_nonconv["Fault_type"] = [
            fault_types_by_case_run.get((case, int(run)), "")
            if case and pd.notna(run) and float(run).is_integer()
            else ""
            for case, run in zip(cases, runs)
        ]
        for column in NONCONV_COLUMNS:
            if column not in df_nonconv.columns:
                df_nonconv[column] = ""
    return df_nonconv[NONCONV_COLUMNS].sort_values(by=["Case", "Run", "Source", "Signal"]).reset_index(drop=True)


def find_non_convergent_cases_for_project(
    project_root: str | Path,
    cb_iip_limit: float | None = None,
    cb_iir_limit: float | None = None,
    fault_types_by_case_run: dict[tuple[str, int], str] | None = None,
    pni_case_mode: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    root = Path(project_root)
    case_root = root / "Case_folder"
    if not case_root.is_dir():
        return [], []
    warnings: list[str] = []
    df_stat = (
        _read_stat_files(root, pni_case_mode=pni_case_mode)
        if fault_types_by_case_run is None
        else pd.DataFrame(columns=["Case", "Run#", "Fault_type"])
    )
    df_nonconv = _find_non_convergent_cases(
        case_root,
        df_stat,
        normalize_positive_float(cb_iip_limit, NONCONV_CB_IIP_LIMIT),
        normalize_positive_float(cb_iir_limit, NONCONV_CB_IIR_LIMIT),
        warnings=warnings,
        fault_types_by_case_run=fault_types_by_case_run,
        pni_case_mode=pni_case_mode,
    )
    records = df_nonconv.astype(object).where(pd.notna(df_nonconv), "").to_dict("records")
    return records, warnings


def _read_non_convergent_file(
    path: Path,
    cb_iip_limit: float = NONCONV_CB_IIP_LIMIT,
    cb_iir_limit: float = NONCONV_CB_IIR_LIMIT,
    pni_case_mode: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    case_name = (
        pni_case_name_from_path(path) if pni_case_mode else None
    ) or path.parent.name.split(".")[0]
    source = path.stem.replace("_01_0001", "")
    records: list[dict[str, Any]] = []
    df_summary, warning = _read_cb_summary(path)
    if df_summary.empty or "Run#" not in df_summary.columns:
        return records, warning

    current_cols = [col for col in df_summary.columns if "II" in str(col)]
    for _, row in df_summary.iterrows():
        run = pd.to_numeric(row["Run#"], errors="coerce")
        if pd.isna(run):
            continue
        for signal in current_cols:
            value_raw = row[signal]
            value = pd.to_numeric(value_raw, errors="coerce")
            reason = None
            if pd.isna(value):
                reason = "Non-numeric or NaN current"
            elif not np.isfinite(value):
                reason = "Non-finite current"
            elif signal == "CB_IIp" and abs(value) > cb_iip_limit:
                reason = f"CB_IIp above {cb_iip_limit:g}"
            elif signal == "CB_IIr" and abs(value) > cb_iir_limit:
                reason = f"CB_IIr above {cb_iir_limit:g}"
            if reason:
                records.append({"Case": case_name, "Run": int(run), "Source": source, "Signal": signal, "Reason": reason, "Value": value_raw, "File": path.name})
    return records, warning


def _read_cb_summary(path: Path) -> tuple[pd.DataFrame, str | None]:
    failures: list[str] = []
    for skiprows in ([0], None):
        try:
            df = pd.read_csv(path, skiprows=skiprows, header=0, sep=r"\s+", engine="python", dtype=str)
        except (OSError, UnicodeError, pd.errors.ParserError, ValueError) as exc:
            failures.append(str(exc))
            continue
        if "Run#" in df.columns:
            return df, None
        failures.append("missing Run# column")
    reason = "; ".join(dict.fromkeys(failures)) or "unsupported file structure"
    return pd.DataFrame(), f"Skipped unreadable CB summary {path.name}: {reason}"


def _nonconv_keys(df_nonconv: pd.DataFrame) -> set[tuple[str, int]]:
    if df_nonconv.empty:
        return set()
    return set(zip(df_nonconv["Case"], df_nonconv["Run"].astype(int)))


def _high_voltage_exclusion_dataframe(
    detected_rows: list[dict[str, Any]],
    proposals: list[dict[str, object]],
    voltage_key: str,
    inf_paths: list[Path],
    df_stat: pd.DataFrame,
    available_keys: set[tuple[str, str, int, str]] | None = None,
    *,
    pni_case_mode: bool = False,
) -> pd.DataFrame:
    """Build the original detailed HV sheet and retain applied log-only rows."""
    actual_rows = [dict(row) for row in detected_rows]
    detected_keys = {
        key
        for row in detected_rows
        if (
            key := _high_voltage_key(
                voltage_key,
                row.get("Case", ""),
                row.get("Run", ""),
                row.get("MM_name", ""),
            )
        )
        is not None
    }
    scope_runs = {
        (case.casefold(), run)
        for inf_path in inf_paths
        for case, run in [
            case_run_from_inf_path(
                inf_path,
                pni_case_mode=pni_case_mode,
            )
        ]
    }
    normalized_voltage = normalize_voltage(voltage_key)
    for proposal in proposals:
        key = _high_voltage_key(
            proposal.get("Voltage", ""),
            proposal.get("Case", ""),
            proposal.get("Run", ""),
            proposal.get("MM_name", ""),
        )
        if (
            key is None
            or key[0] != normalized_voltage
            or (key[1], key[2]) not in scope_runs
            or (available_keys is not None and key not in available_keys)
            or not bool(proposal.get("Applied", False))
            or key in detected_keys
        ):
            continue
        actual_rows.append(
            {
                column: proposal.get(column, "")
                for column in HIGH_VOLTAGE_COLUMNS
                if column != "Fault_type"
            }
        )
        detected_keys.add(key)
    return _map_exclusion_fault_types(
        pd.DataFrame(actual_rows),
        df_stat,
        HIGH_VOLTAGE_COLUMNS,
    )


def _map_exclusion_fault_types(df: pd.DataFrame, df_stat: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=columns)
    df = df.copy()
    df["Run"] = pd.to_numeric(df["Run"], errors="coerce")
    if not df_stat.empty:
        fault_types = _fault_types_by_case_run(df_stat)
        cases = df["Case"].fillna("").astype(str).str.strip().str.casefold()
        runs = pd.to_numeric(df["Run"], errors="coerce")
        df["Fault_type"] = [
            fault_types.get((case, int(run)), np.nan)
            if case and pd.notna(run) and float(run).is_integer()
            else np.nan
            for case, run in zip(cases, runs)
        ]
    elif "Fault_type" not in df.columns:
        df["Fault_type"] = ""
    df["Run"] = df["Run"].astype("Int64")
    for col in columns:
        if col not in df.columns:
            df[col] = ""
    return df[columns]


def _filter_dataframe_by_scope(df: pd.DataFrame, scope: ScopeEntry) -> pd.DataFrame:
    if df.empty or scope.mode == "full":
        return df
    tokens = [token.casefold() for token in scope.tokens]
    row_text = df.astype(str).agg(" ".join, axis=1).str.casefold()
    matched = row_text.apply(lambda value: any(token in value for token in tokens))
    return df[matched] if scope.mode == "include" else df[~matched]


def _write_workbook(
    path: Path,
    lg_df: pd.DataFrame,
    ll_df: pd.DataFrame,
    nonconv_df: pd.DataFrame,
    high_voltage_df: pd.DataFrame,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        lg_df.to_excel(writer, index=False, sheet_name="LGp")
        ll_df.to_excel(writer, index=False, sheet_name="LLp")
        nonconv_df.to_excel(writer, index=False, sheet_name="NonConv cases")
        high_voltage_df.to_excel(writer, index=False, sheet_name="High voltage exclusions")
        _format_workbook(writer.book)


def _format_workbook(workbook: Any) -> None:
    for ws in workbook.worksheets:
        if ws.max_column:
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}1"
        for col_idx in range(1, ws.max_column + 1):
            cell = ws.cell(1, col_idx)
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="D9EAF7")
            cell.alignment = Alignment(horizontal="center")
