from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import math
import re
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.gridspec import GridSpec

from results_analysis_app import real_rms
from pscad_plotter_app_v3.models import DEFAULT_TOV_WINDOW_S, PlotJob, PlotMode
from pscad_plotter_app_v3.services.plot_naming import time_range_filename_token
from pscad_plotter_app_v3.services.project_conventions import (
    find_stat_file,
    find_stat_files,
    parse_stat_rows,
    pni_case_name_from_path,
    resolve_inf_path_for_group,
)
from pscad_plotter_app_v3.services.waveform_io import (
    InfDescriptor,
    WaveformFrame,
    load_out_columns,
    load_out_frame,
    parse_inf_descriptors,
    pgb_to_out_location,
    standard_out_file_path,
)


@dataclass(slots=True)
class _OutFileColumns:
    time: np.ndarray
    values: dict[int, np.ndarray]

    @property
    def nbytes(self) -> int:
        return int(self.time.nbytes + sum(value.nbytes for value in self.values.values()))


class MatplotlibRenderer:
    """Render the MM waveform plots used by the analysis application."""

    FIGSIZE = (15, 8)
    DPI = 300
    PHASE_COLS = [1, 2, 3]
    PHASE_COLOURS = ["red", "green", "blue"]
    LINEWIDTH_GRID = 0.25
    GRID_ALPHA = 0.6
    LINEWIDTH_TRACE = 0.6
    LINEWIDTH_ANNO = 0.7
    LINEWIDTH_LIMIT_THIN = 0.5
    LINEWIDTH_LIMIT_THICK = 1.0
    FONTSIZE_TITLE = 13
    FONTSIZE_ANNO = 10
    FONTSIZE_LEGEND = 9
    ANNOTATION_COLOUR = "#b04cff"
    PAD_YLIM = 0.07
    WINDOW_MULTIPLIER = 1
    ANNO_X_OFFSET = -0.002
    ANNO_Y_OFFSET = 0.02
    ANNO_Y_LIMIT_PAD = 0.10
    TIGHT_LAYOUT_PAD = 2.0
    SAFETY_MARGIN = 1.15
    TIME_TOV = DEFAULT_TOV_WINDOW_S
    INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*]+')
    MAX_INF_CACHE = 128
    MAX_STAT_FILE_CACHE = 256
    MAX_EVENT_INFO_CACHE = 128
    MAX_OUT_FILE_CACHE = 256
    MAX_OUT_CACHE_BYTES = 1024 * 1024 * 1024
    MAX_GROUP_FRAME_CACHE = 256
    MAX_GROUP_FRAME_CACHE_BYTES = 512 * 1024 * 1024

    def __init__(
        self,
        run_index: dict[str, dict[int, Path | tuple[Path, ...]]],
        check_cancel: Callable[[], None] | None = None,
        pni_case_mode: bool = False,
    ) -> None:
        self.run_index = run_index
        self._check_cancel = check_cancel
        self.pni_case_mode = bool(pni_case_mode)
        self._inf_cache: OrderedDict[Path, list[InfDescriptor]] = OrderedDict()
        self._stat_file_cache: OrderedDict[Path, Path | None] = OrderedDict()
        self._event_info_cache: OrderedDict[Path, dict[int, dict[str, object]]] = OrderedDict()
        self._pni_stat_files_cache: OrderedDict[Path, tuple[Path, ...]] = OrderedDict()
        self._pni_event_info_cache: OrderedDict[
            tuple[Path, ...], dict[int, dict[str, object]]
        ] = OrderedDict()
        self._out_file_cache: OrderedDict[Path, _OutFileColumns] = OrderedDict()
        self._out_cache_bytes = 0
        self._group_frame_cache: OrderedDict[tuple[Path, str, str], WaveformFrame] = OrderedDict()
        self._group_cache_bytes = 0

    def render(self, job: PlotJob) -> Path:
        if job.mode is not PlotMode.MM:
            raise ValueError(f"Unsupported plot mode: {job.mode.value}")
        inf_path = self._resolve_inf_path(
            job.case_name,
            job.run_number,
            job.group_label,
        )
        if self.pni_case_mode:
            stat_paths = self._find_pni_stat_files(inf_path)
            event_info = self._load_pni_event_info(stat_paths, job.run_number)
        else:
            stat_path = self._find_stat_file(inf_path.parent)
            event_info = (
                self._load_event_info(stat_path, job.run_number)
                if stat_path is not None
                else None
            )
        descriptors = self._load_inf_descriptors(inf_path)
        output_dir = Path(job.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        if job.trace_type == "Both":
            if job.show_limits and job.limits is None:
                raise ValueError(f"No MM limits configured for {job.group_label} ({job.voltage_kv:g} kV)")
            return self._render_mm_combined(job, inf_path, descriptors, event_info, output_dir)
        if job.show_limits and job.limits is None:
            raise ValueError(f"No MM limits configured for {job.group_label} ({job.voltage_kv:g} kV)")
        return self._render_single(
            job,
            inf_path,
            descriptors,
            event_info,
            output_dir,
            finder=job.trace_type or "LGp",
        )
    def resolve_inf_path(
        self,
        case_name: str,
        run_number: int,
        group_label: str | None = None,
    ) -> Path:
        return self._resolve_inf_path(case_name, run_number, group_label)

    def load_inf_descriptors(self, inf_path: Path) -> list[InfDescriptor]:
        return self._load_inf_descriptors(inf_path)

    def load_standardized_group_frame(
        self,
        inf_path: Path,
        desc_df: list[InfDescriptor],
        group_label: str,
        finder: str,
    ) -> WaveformFrame:
        idx_map = self._filter_signals(desc_df, group_label)
        if finder not in idx_map:
            raise ValueError(f"Signal '{finder}' not available for {group_label}")
        return self._load_standardized_group_frame(
            inf_path,
            group_label,
            finder,
            idx_df=idx_map[finder],
        )

    def _resolve_inf_path(
        self,
        case_name: str,
        run_number: int,
        group_label: str | None = None,
    ) -> Path:
        try:
            source = self.run_index[case_name][run_number]
        except KeyError as exc:
            raise FileNotFoundError(f"Missing .inf file for case '{case_name}' run {run_number}") from exc
        if group_label is None:
            if isinstance(source, Path):
                return source
            if len(source) == 1:
                return source[0]
            raise ValueError(
                f"A MM group is required to resolve PNI case '{case_name}' run {run_number}"
            )
        return resolve_inf_path_for_group(source, group_label)

    def _render_mm_combined(self, job: PlotJob, inf_path: Path, desc_df: list[InfDescriptor], event_info: dict[str, object] | None, output_dir: Path) -> Path:
        idx_map = self._filter_signals(desc_df, job.group_label)
        if "LGp" not in idx_map or "LLp" not in idx_map:
            raise ValueError(f"Combined MM plot requires LGp and LLp for {job.group_label}")

        policy = self._get_group_policy()
        out_cache: dict[int, _OutFileColumns] = {}
        # Both traces are normally backed by the same .out files. Load their
        # union once so the second trace does not reparse the text file.
        self._load_out_files(
            inf_path,
            [*idx_map["LGp"], *idx_map["LLp"]],
            out_cache,
        )
        bundle_lg = self._process_finder(job, inf_path, idx_map["LGp"], "LGp", "LGp", event_info, policy, out_cache, show_limits=job.show_limits, tov_window_s=job.tov_window_s, real_rms_enabled=job.real_rms)
        bundle_ll = self._process_finder(job, inf_path, idx_map["LLp"], "LLp", "LLp", event_info, policy, out_cache, show_limits=job.show_limits, tov_window_s=job.tov_window_s, real_rms_enabled=job.real_rms)
        basename, title = self._make_labels(job.case_name, job.group_label, job.run_number, "LGp", event_info, combine=True)

        out = output_dir / f"{basename}_3Ph.png"
        plt.figure(figsize=(self.FIGSIZE[0], 2 * self.FIGSIZE[1]))
        if job.show_three_phase_overview:
            gs = GridSpec(4, 3, height_ratios=[1, 1, 1, 1])

            ax_top_lg = plt.subplot(gs[0, :])
            self._configure_axes(ax_top_lg, bundle_lg["df"], bundle_lg["ylim"], bundle_lg["policy"], legends_left=job.legends_left)
            self._add_limits_if_applicable(ax_top_lg, bundle_lg["limits_pack"], legends_left=job.legends_left)

            for index in range(3):
                axis = plt.subplot(gs[1, index])
                self._configure_axes(axis, bundle_lg["df"], bundle_lg["ylim"], bundle_lg["policy"], phase_y=[index + 1], colors=[self.PHASE_COLOURS[index]])
                axis.set_xlim(bundle_lg["xwin_peak"])
                self._render_window_markers_if_enabled(axis, job, bundle_lg["t_peak"])
                self._render_insulation_limits(axis, bundle_lg["limits_pack"])
                if index == bundle_lg["phase_idx"]:
                    self._render_peak_annotation(axis, bundle_lg["t_peak"], bundle_lg["y_peak"], bundle_lg["unit_suffix"], "black")

            ax_top_ll = plt.subplot(gs[2, :])
            self._configure_axes(ax_top_ll, bundle_ll["df"], bundle_ll["ylim"], bundle_ll["policy"], legends_left=job.legends_left)
            self._add_limits_if_applicable(ax_top_ll, bundle_ll["limits_pack"], legends_left=job.legends_left)

            for index in range(3):
                axis = plt.subplot(gs[3, index])
                self._configure_axes(axis, bundle_ll["df"], bundle_ll["ylim"], bundle_ll["policy"], phase_y=[index + 1], colors=[self.PHASE_COLOURS[index]])
                axis.set_xlim(bundle_ll["xwin_peak"])
                self._render_window_markers_if_enabled(axis, job, bundle_ll["t_peak"])
                self._render_insulation_limits(axis, bundle_ll["limits_pack"])
                if index == bundle_ll["phase_idx"]:
                    self._render_peak_annotation(axis, bundle_ll["t_peak"], bundle_ll["y_peak"], bundle_ll["unit_suffix"], "black")
        else:
            gs = GridSpec(2, 1)
            ax_top_lg = plt.subplot(gs[0, 0])
            self._configure_axes(ax_top_lg, bundle_lg["df"], bundle_lg["ylim"], bundle_lg["policy"], legends_left=job.legends_left)
            self._add_limits_if_applicable(ax_top_lg, bundle_lg["limits_pack"], legends_left=job.legends_left)

            ax_top_ll = plt.subplot(gs[1, 0])
            self._configure_axes(ax_top_ll, bundle_ll["df"], bundle_ll["ylim"], bundle_ll["policy"], legends_left=job.legends_left)
            self._add_limits_if_applicable(ax_top_ll, bundle_ll["limits_pack"], legends_left=job.legends_left)

        self._finalize_plot(out, title)
        return out

    def _render_single(self, job: PlotJob, inf_path: Path, desc_df: list[InfDescriptor], event_info: dict[str, object] | None, output_dir: Path, finder: str) -> Path:
        idx_map = self._filter_signals(desc_df, job.group_label)
        display_finder = finder
        source_finder = finder
        if job.real_rms and finder in {"LGr", "LLr"}:
            source_finder = "LGp" if finder == "LGr" else "LLp"
        if source_finder not in idx_map:
            raise ValueError(f"Signal '{source_finder}' not available for {job.group_label}")
        policy = self._get_group_policy()
        bundle = self._process_finder(
            job,
            inf_path,
            idx_map[source_finder],
            display_finder,
            source_finder,
            event_info,
            policy,
            {},
            show_limits=job.show_limits,
            tov_window_s=job.tov_window_s,
            real_rms_enabled=job.real_rms,
        )
        out = output_dir / f"{bundle['basename']}_3Ph.png"

        plt.figure(figsize=self.FIGSIZE)
        self._render_three_phase_signal_axes(
            job,
            bundle["df"],
            bundle["ylim"],
            bundle["policy"],
            bundle,
            limits_pack=bundle["limits_pack"],
        )
        self._finalize_plot(out, bundle["title"])
        return out

    def _render_three_phase_signal_axes(
        self,
        job: PlotJob,
        data: WaveformFrame,
        ylim: tuple[float, float],
        policy: dict[str, Any],
        analysis: dict[str, Any],
        *,
        limits_pack: dict[str, float] | None = None,
    ) -> None:
        if job.show_three_phase_overview:
            gs = GridSpec(2, 3, height_ratios=[1, 1])
            ax_top = plt.subplot(gs[0, :])
            self._configure_axes(ax_top, data, ylim, policy, legends_left=job.legends_left)
            if limits_pack:
                self._add_limits_if_applicable(ax_top, limits_pack, legends_left=job.legends_left)
            self._render_rms_annotations_if_enabled(ax_top, data, job, policy)

            for index in range(3):
                axis = plt.subplot(gs[1, index])
                self._configure_axes(axis, data, ylim, policy, phase_y=[index + 1], colors=[self.PHASE_COLOURS[index]])
                axis.set_xlim(analysis["xwin_peak"])
                self._render_window_markers_if_enabled(axis, job, analysis["t_peak"])
                if limits_pack:
                    self._render_insulation_limits(axis, limits_pack)
                if index == analysis["phase_idx"]:
                    self._render_peak_annotation(axis, analysis["t_peak"], analysis["y_peak"], policy["unit_suffix"], "black")
            return

        axis = plt.subplot(111)
        self._configure_axes(axis, data, ylim, policy, legends_left=job.legends_left)
        if limits_pack:
            self._add_limits_if_applicable(axis, limits_pack, legends_left=job.legends_left)
        self._render_rms_annotations_if_enabled(axis, data, job, policy)

    def _process_finder(
        self,
        job: PlotJob,
        inf_path: Path,
        idx_df: list[InfDescriptor],
        finder: str,
        type_tag: str,
        event_info: dict[str, object] | None,
        policy: dict[str, Any],
        out_cache: dict[int, _OutFileColumns],
        show_limits: bool,
        tov_window_s: float,
        real_rms_enabled: bool = False,
    ) -> dict[str, Any]:
        data = self._load_standardized_group_frame(
            inf_path,
            job.group_label,
            finder,
            idx_df=idx_df,
            out_cache=out_cache,
            source_finder=finder if not real_rms_enabled else type_tag,
        )
        if real_rms_enabled:
            frequency = job.real_rms_frequency_hz or real_rms.DEFAULT_REAL_RMS_FREQUENCY_HZ
            cache_key = (inf_path, str(job.group_label), f"Real{finder}:{float(frequency):g}")
            cached = self._group_frame_cache.get(cache_key)
            if cached is None:
                cached = real_rms.compute_real_rms(data, frequency).frame
                self._remember_group_frame(cache_key, cached)
            else:
                self._group_frame_cache.move_to_end(cache_key)
            data = cached
        group_label = job.group_label
        data = self._crop_to_job_time_range(job, data)
        analysis = self._analyze_data(data, type_tag, policy, job.limits, show_limits, tov_window_s, job.tov_window_count)
        basename, title = self._make_labels(job.case_name, group_label, job.run_number, finder, event_info)
        basename = self._basename_with_time_range(job, basename)
        basename = self._basename_with_plot_variant(job, basename)
        return {
            "df": data,
            "finder": finder,
            "policy": policy,
            "unit_suffix": policy["unit_suffix"],
            "title": title,
            "basename": basename,
            "ylim": analysis["ylim"],
            "limits_pack": analysis["limits_pack"],
            "t_peak": analysis["t_peak"],
            "y_peak": analysis["y_peak"],
            "phase_idx": analysis["phase_idx"],
            "xwin_peak": analysis["xwin_peak"],
        }

    def _load_inf_descriptors(self, inf_path: Path) -> list[InfDescriptor]:
        if inf_path in self._inf_cache:
            self._inf_cache.move_to_end(inf_path)
            return self._inf_cache[inf_path]
        desc_df = parse_inf_descriptors(inf_path)
        self._remember_cache_item(self._inf_cache, inf_path, desc_df, self.MAX_INF_CACHE)
        return desc_df

    def _load_event_info(self, stat_path: Path, run_number: int) -> dict[str, object] | None:
        if not stat_path.exists():
            return None
        if stat_path in self._event_info_cache:
            self._event_info_cache.move_to_end(stat_path)
            return self._event_info_cache[stat_path].get(int(run_number))
        event_info_by_run: dict[int, dict[str, object]] = {}
        for row in parse_stat_rows(stat_path):
            event_info_by_run.setdefault(int(row["run_number"]), row)
        self._remember_cache_item(
            self._event_info_cache,
            stat_path,
            event_info_by_run,
            self.MAX_EVENT_INFO_CACHE,
        )
        return event_info_by_run.get(int(run_number))

    def _find_stat_file(self, directory: Path) -> Path | None:
        if directory in self._stat_file_cache:
            self._stat_file_cache.move_to_end(directory)
            return self._stat_file_cache[directory]
        stat_path = find_stat_file(directory)
        self._remember_cache_item(
            self._stat_file_cache,
            directory,
            stat_path,
            self.MAX_STAT_FILE_CACHE,
        )
        return stat_path

    def _find_pni_stat_files(self, inf_path: Path) -> tuple[Path, ...]:
        logical_case = pni_case_name_from_path(inf_path)
        if logical_case is None:
            stat_path = self._find_stat_file(inf_path.parent)
            return (stat_path,) if stat_path is not None else ()

        case_dir = inf_path.parents[1]
        if case_dir.name.casefold() != logical_case.casefold():
            return ()
        if case_dir in self._pni_stat_files_cache:
            self._pni_stat_files_cache.move_to_end(case_dir)
            return self._pni_stat_files_cache[case_dir]

        stat_paths = tuple(
            sorted(
                stat_path
                for subsystem_dir in case_dir.iterdir()
                if subsystem_dir.is_dir()
                for stat_path in find_stat_files(subsystem_dir)
            )
        )
        self._remember_cache_item(
            self._pni_stat_files_cache,
            case_dir,
            stat_paths,
            self.MAX_STAT_FILE_CACHE,
        )
        return stat_paths

    def _load_pni_event_info(
        self,
        stat_paths: tuple[Path, ...],
        run_number: int,
    ) -> dict[str, object] | None:
        if not stat_paths:
            return None
        if stat_paths in self._pni_event_info_cache:
            self._pni_event_info_cache.move_to_end(stat_paths)
            return self._pni_event_info_cache[stat_paths].get(int(run_number))

        event_info_by_run: dict[int, dict[str, object]] = {}
        for stat_path in stat_paths:
            for parsed_row in parse_stat_rows(stat_path):
                run = int(parsed_row["run_number"])
                row = dict(parsed_row)
                missing_fault = bool(row.get("fault_metadata_missing"))
                if missing_fault:
                    row["fault_raw"] = "0"
                    row["fault_label"] = "No fault"
                current = event_info_by_run.get(run)
                if current is None:
                    event_info_by_run[run] = row
                elif current.get("fault_metadata_missing") and not missing_fault:
                    current = dict(current)
                    current["fault_raw"] = row["fault_raw"]
                    current["fault_label"] = row["fault_label"]
                    current["fault_metadata_missing"] = False
                    event_info_by_run[run] = current

        self._remember_cache_item(
            self._pni_event_info_cache,
            stat_paths,
            event_info_by_run,
            self.MAX_EVENT_INFO_CACHE,
        )
        return event_info_by_run.get(int(run_number))

    def _load_standardized_group_frame(
        self,
        inf_path: Path,
        group_label: str,
        finder: str,
        *,
        idx_df: list[InfDescriptor],
        out_cache: dict[int, _OutFileColumns] | None = None,
        source_finder: str | None = None,
    ) -> WaveformFrame:
        source_finder = source_finder or finder
        key = (inf_path, str(group_label), str(source_finder))
        cached = self._group_frame_cache.get(key)
        if cached is not None:
            self._group_frame_cache.move_to_end(key)
            return cached

        frame = self._load_out_files(
            inf_path,
            idx_df,
            out_cache if out_cache is not None else {},
        )
        frame = self._standardize_phase_labels(frame, source_finder)
        self._remember_group_frame(key, frame)
        return frame

    def _load_out_file_columns(
        self,
        out_file: Path,
        columns: list[int],
    ) -> _OutFileColumns:
        required = sorted({0, *(int(column) for column in columns)})
        cached = self._out_file_cache.get(out_file)
        if cached is None:
            missing = [column for column in required if column != 0]
        else:
            missing = [column for column in required if column != 0 and column not in cached.values]
            if not missing:
                self._out_file_cache.move_to_end(out_file)
                return cached

        read_columns = [0, *missing] if cached is not None else required
        try:
            loaded = load_out_columns(out_file, read_columns, self._check_cancel)
            time_values = cached.time if cached is not None else loaded.pop(0)
            values = dict(cached.values) if cached is not None else {}
            values.update({column: loaded[column] for column in missing})
        except (OSError, ValueError, IndexError):
            # Preserve the waveform reader's tolerant fallback for files
            # whose spacing or header makes loadtxt reject the fast path.
            frame = load_out_frame(out_file, self._check_cancel)
            time_values = cached.time if cached is not None else frame.column_values(0).copy()
            values = dict(cached.values) if cached is not None else {}
            for column in missing:
                values[column] = frame.column_values(column).copy()

        data = _OutFileColumns(time_values, values)
        self._remember_out_file_columns(out_file, data)
        return data

    def _remember_out_frame(self, out_file: Path, frame: WaveformFrame) -> None:
        """Keep compatibility for callers/tests that seed a complete frame."""
        self._remember_out_file_columns(
            out_file,
            _OutFileColumns(
                frame.column_values(0).copy(),
                {
                    column: frame.column_values(column).copy()
                    for column in range(1, frame.values.shape[1])
                },
            ),
        )

    def _remember_out_file_columns(self, out_file: Path, data: _OutFileColumns) -> None:
        previous = self._out_file_cache.pop(out_file, None)
        if previous is not None:
            self._out_cache_bytes -= previous.nbytes
        if data.nbytes > self.MAX_OUT_CACHE_BYTES:
            return
        self._out_file_cache[out_file] = data
        self._out_cache_bytes += data.nbytes
        while self._out_file_cache and (
            len(self._out_file_cache) > self.MAX_OUT_FILE_CACHE
            or self._out_cache_bytes > self.MAX_OUT_CACHE_BYTES
        ):
            _evicted_path, evicted = self._out_file_cache.popitem(last=False)
            self._out_cache_bytes -= evicted.nbytes

    def _remember_group_frame(
        self,
        key: tuple[Path, str, str],
        frame: WaveformFrame,
    ) -> None:
        previous = self._group_frame_cache.pop(key, None)
        if previous is not None:
            self._group_cache_bytes -= int(previous.values.nbytes)
        frame_bytes = int(frame.values.nbytes)
        if frame_bytes > self.MAX_GROUP_FRAME_CACHE_BYTES:
            return
        self._group_frame_cache[key] = frame
        self._group_cache_bytes += frame_bytes
        while self._group_frame_cache and (
            len(self._group_frame_cache) > self.MAX_GROUP_FRAME_CACHE
            or self._group_cache_bytes > self.MAX_GROUP_FRAME_CACHE_BYTES
        ):
            _evicted_key, evicted = self._group_frame_cache.popitem(last=False)
            self._group_cache_bytes -= int(evicted.values.nbytes)

    def _remember_cache_item(self, cache: OrderedDict, key: Any, value: Any, max_size: int) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)

    def _filter_signals(self, desc_df: list[InfDescriptor], group_label: str) -> dict[str, list[InfDescriptor]]:
        sub = [row for row in desc_df if row.Group == group_label]
        idx_map: dict[str, list[InfDescriptor]] = {}
        for tag in ("LGp", "LLp", "LGr", "LLr"):
            pattern = rf"(?:^|[_:]){re.escape(tag)}(?:$|[_:])"
            rows = [row for row in sub if re.search(pattern, str(row.Description))]
            if rows:
                idx_map[tag] = sorted(rows, key=lambda row: row.Description)
        if not idx_map:
            raise ValueError(f"No matching instantaneous signals for {group_label}")
        return idx_map

    def _load_out_files(
        self,
        inf_file: Path,
        idx_df: list[InfDescriptor],
        out_cache: dict[int, _OutFileColumns],
    ) -> WaveformFrame:
        rows_by_file: dict[int, list[InfDescriptor]] = {}
        for row in idx_df:
            file_number, _column_number = pgb_to_out_location(int(row.PGB))
            rows_by_file.setdefault(file_number, []).append(row)

        for file_number, rows in rows_by_file.items():
            requested_columns = [
                pgb_to_out_location(int(row.PGB))[1]
                for row in rows
            ]
            data = out_cache.get(file_number)
            if data is None or any(column not in data.values for column in requested_columns):
                out_file = standard_out_file_path(inf_file, file_number)
                data = self._load_out_file_columns(out_file, requested_columns)
                out_cache[file_number] = data

        arrays: list[np.ndarray] = []
        columns: list[str] = []
        for row in idx_df:
            pgb = int(row.PGB)
            name = str(row.Description)
            file_number, col_number = pgb_to_out_location(pgb)
            data = out_cache[file_number]
            if not arrays:
                arrays.append(data.time)
                columns.append("Time (s)")
            arrays.append(data.values[col_number])
            columns.append(name)
        if len(arrays) < 2:
            raise ValueError(f"Expected at least 2 columns (time + signal), got {len(arrays)}")
        return WaveformFrame(np.column_stack(arrays), columns)

    @staticmethod
    def _get_group_policy() -> dict[str, Any]:
        return {
            "unit_suffix": "kV",
            "draw_limits": True,
            "yaxis_label": "Voltage [kV]",
            "limits_mode": "MM",
        }

    @staticmethod
    def _standardize_phase_labels(df: WaveformFrame, finder: str) -> WaveformFrame:
        phase_cols = df.columns[1:]
        ll_mapping = {"a": "ab", "b": "bc", "c": "ca"}
        new_cols = []
        for col in phase_cols:
            phase = str(col).replace("MM_", "").replace(f"{finder}_", "")
            if "LL" in finder:
                phase = ll_mapping.get(phase, phase)
            new_cols.append(f"V_{phase}")
        return df.renamed([df.columns[0]] + new_cols)

    def _analyze_data(
        self,
        df: WaveformFrame,
        type_tag: str,
        policy: dict[str, Any],
        limits: Any,
        show_limits: bool,
        tov_window_s: float,
        tov_window_count: int,
    ) -> dict[str, Any]:
        limits_pack = self._compute_insulation_limits(type_tag, policy, limits) if show_limits else {}
        t_peak, y_peak, phase_idx = self._compute_peaks(df)
        ylim = self._compute_ylimits(df, limits_pack if policy["draw_limits"] else {})
        xwin_peak = self._window_peak_centered(t_peak, tov_window_s, tov_window_count)
        return {
            "limits_pack": limits_pack if policy["draw_limits"] else {},
            "t_peak": t_peak,
            "y_peak": y_peak,
            "phase_idx": phase_idx,
            "ylim": ylim,
            "xwin_peak": xwin_peak,
        }

    def _compute_insulation_limits(self, type_tag: str, policy: dict[str, Any], limits: Any) -> dict[str, float]:
        if policy.get("limits_mode") != "MM" or limits is None:
            return {}
        result: dict[str, float] = {}
        if type_tag == "LGp":
            result["siwl"] = limits.siwl_lg
            result["sdpf"] = limits.sdpf_lg * math.sqrt(2)
        elif type_tag == "LLp":
            result["siwl"] = limits.siwl_ll
            result["sdpf"] = limits.sdpf_ll * math.sqrt(2)
        else:
            return {}
        result["siwl_margin"] = result["siwl"] / self.SAFETY_MARGIN
        result["sdpf_margin"] = result["sdpf"] / self.SAFETY_MARGIN
        return result

    def _compute_peaks(self, df: WaveformFrame) -> tuple[float, float, int]:
        return df.peak_abs()

    def _compute_ylimits(self, df: WaveformFrame, limits_pack: dict[str, float]) -> tuple[float, float]:
        return df.y_limits(limits_pack, self.PAD_YLIM)

    @staticmethod
    def _crop_to_job_time_range(job: PlotJob, frame: WaveformFrame) -> WaveformFrame:
        return frame.time_window(job.time_start_s, job.time_end_s)

    def _basename_with_time_range(self, job: PlotJob, basename: str) -> str:
        token = time_range_filename_token(job.time_start_s, job.time_end_s)
        return f"{basename}_{token}" if token else basename

    def _basename_with_plot_variant(self, job: PlotJob, basename: str) -> str:
        token = self._sanitize_filename_token(str(job.plot_variant or ""))
        return f"{basename}_{token}" if job.plot_variant else basename

    def _window_peak_centered(self, t_peak: float, tov_window_s: float, tov_window_count: int) -> tuple[float, float]:
        width = float(tov_window_s) * max(1, int(tov_window_count)) * self.WINDOW_MULTIPLIER
        return t_peak - width, t_peak + width

    def _make_labels(self, case_name: str, group_label: str, run_number: int, finder: str, event_info: dict[str, object] | None, combine: bool = False) -> tuple[str, str]:
        group_safe = self._sanitize_filename_token(group_label)
        finder_safe = self._sanitize_filename_token(finder)
        if event_info is not None:
            fault_raw = str(event_info.get("fault_raw", "0"))
            fault_label = str(event_info.get("fault_label", fault_raw or "No fault"))
            event_title = self._format_event_title(event_info)
            if fault_label == "No fault" or fault_raw == "0":
                basename = f"{case_name}_{group_safe}_{run_number:03d}_{finder_safe}"
                title = f"Case: {case_name} | Group: {group_label} | Run: {run_number} | {event_title} | {finder}"
            else:
                fault_safe = self._sanitize_filename_token(fault_label)
                basename = f"{case_name}_{group_safe}_{fault_safe}_{run_number:03d}_{finder_safe}"
                title = f"Case: {case_name} | Group: {group_label} | Run: {run_number} | Fault: {fault_label} | {event_title} | {finder}"
        else:
            basename = f"{case_name}_{group_safe}_{run_number:03d}_{finder_safe}"
            title = f"Case: {case_name} | Group: {group_label} | Run: {run_number} | {finder}"
        if combine:
            basename = re.sub(f"_{re.escape(finder_safe)}$", "_LGp_LLp", basename)
            title = re.sub(f" \\| {re.escape(finder)}$", " | LGp & LLp", title)
        return basename, title

    def _format_event_title(self, event_info: dict[str, object]) -> str:
        phase_values = event_info.get("event_times_s")
        if isinstance(phase_values, dict):
            phase_parts = [
                (phase, self._format_event_time(phase_values.get(phase)))
                for phase in ("a", "b", "c")
                if phase_values.get(phase) is not None
            ]
            if len(phase_parts) > 1 and len({value for _, value in phase_parts}) > 1:
                return " | ".join(f"Tevent_{phase}: {value}" for phase, value in phase_parts)
        return f"Tevent: {self._format_event_time(event_info.get('event_time_s'))}"

    @staticmethod
    def _format_event_time(value: object) -> str:
        if value is None:
            return "N/A"
        try:
            return f"{float(value):.4f}s"
        except (TypeError, ValueError):
            return str(value)

    def _sanitize_filename_token(self, value: str) -> str:
        sanitized = self.INVALID_FILENAME_CHARS.sub("_", value.strip())
        sanitized = re.sub(r"\s+", "_", sanitized)
        sanitized = sanitized.rstrip(". ")
        return sanitized or "value"

    def _render_insulation_limits(self, ax: plt.Axes, limits_pack: dict[str, float]) -> None:
        if "siwl" in limits_pack:
            for value in [limits_pack["siwl"], -limits_pack["siwl"]]:
                ax.axhline(value, color="red", linestyle="--", linewidth=self.LINEWIDTH_LIMIT_THIN)
            for value in [limits_pack["siwl_margin"], -limits_pack["siwl_margin"]]:
                ax.axhline(value, color="orange", linestyle="--", linewidth=self.LINEWIDTH_LIMIT_THIN)
        if "sdpf" in limits_pack:
            for value in [limits_pack["sdpf"], -limits_pack["sdpf"]]:
                ax.axhline(value, color="red", linestyle="--", linewidth=self.LINEWIDTH_LIMIT_THICK)
            for value in [limits_pack["sdpf_margin"], -limits_pack["sdpf_margin"]]:
                ax.axhline(value, color="orange", linestyle="--", linewidth=self.LINEWIDTH_LIMIT_THICK)

    def _render_insulation_limits_legend(self, ax: plt.Axes, limits_pack: dict[str, float], *, legends_left: bool = False) -> None:
        handles = []
        if "siwl" in limits_pack:
            handles.append(plt.Line2D([], [], color="red", ls="--", lw=self.LINEWIDTH_LIMIT_THIN, label="SIWL limit"))
            handles.append(plt.Line2D([], [], color="orange", ls="--", lw=self.LINEWIDTH_LIMIT_THIN, label="SIWL safety margin"))
        if "sdpf" in limits_pack:
            handles.append(plt.Line2D([], [], color="red", ls="--", lw=self.LINEWIDTH_LIMIT_THICK, label="SDPF limit"))
            handles.append(plt.Line2D([], [], color="orange", ls="--", lw=self.LINEWIDTH_LIMIT_THICK, label="SDPF safety margin"))
        if handles:
            ax.legend(handles=handles, loc="lower left" if legends_left else "lower right", fontsize=self.FONTSIZE_LEGEND)

    def _add_limits_if_applicable(self, ax: plt.Axes, limits_pack: dict[str, float], *, legends_left: bool = False) -> None:
        if limits_pack:
            self._render_insulation_limits(ax, limits_pack)
            self._render_insulation_limits_legend(ax, limits_pack, legends_left=legends_left)

    def _render_tov_window(self, ax: plt.Axes, t_peak: float, tov_window_s: float, tov_window_count: int) -> None:
        for index in range(0, max(1, int(tov_window_count)) + 1):
            offset = index * float(tov_window_s)
            ax.axvline(t_peak - offset, color="violet", lw=self.LINEWIDTH_ANNO, ls="--")
            ax.axvline(t_peak + offset, color="violet", lw=self.LINEWIDTH_ANNO, ls="--")

    def _render_window_markers_if_enabled(self, ax: plt.Axes, job: PlotJob, t_peak: float) -> None:
        if not job.show_tov_windows:
            return
        self._render_tov_window(ax, t_peak, job.tov_window_s, job.tov_window_count)

    def _render_peak_annotation(self, ax: plt.Axes, t_peak: float, y_peak: float, unit_suffix: str, color: str) -> None:
        ylim = ax.get_ylim()
        y_range = ylim[1] - ylim[0]
        y_offset = self.ANNO_Y_OFFSET * y_range
        y_text = y_peak + y_offset if y_peak >= 0 else y_peak - y_offset
        vertical_align = "bottom" if y_peak >= 0 else "top"
        self._expand_ylim_for_peak_annotation(ax, y_text, vertical_align, y_range)
        ax.axvline(t_peak, color=color, lw=self.LINEWIDTH_ANNO, ls="--")
        unit = f" {unit_suffix}" if unit_suffix else ""
        ax.annotate(
            f"{y_peak:.1f}{unit} @ {t_peak:.3f} s",
            xy=(t_peak, y_peak),
            xytext=(t_peak + self.ANNO_X_OFFSET, y_text),
            textcoords="data",
            color=color,
            fontsize=self.FONTSIZE_ANNO,
            ha="right",
            va=vertical_align,
        )

    def _render_rms_annotations_if_enabled(
        self,
        ax: plt.Axes,
        data: WaveformFrame,
        job: PlotJob,
        policy: dict[str, Any],
    ) -> None:
        if not (job.annotate_max or job.annotate_min):
            return
        if job.show_three_phase_overview or job.trace_type not in {"LGr", "LLr"}:
            return
        if data.values.shape[1] < 2:
            return
        if job.annotate_max:
            self._render_extreme_annotation(ax, data, policy, use_max=True)
        if job.annotate_min:
            self._render_extreme_annotation(ax, data, policy, use_max=False)

    def _render_extreme_annotation(
        self,
        ax: plt.Axes,
        data: WaveformFrame,
        policy: dict[str, Any],
        *,
        use_max: bool,
    ) -> None:
        values = data.values[:, 1:]
        finite = np.isfinite(values)
        if not np.any(finite):
            return
        masked = np.where(finite, values, -np.inf if use_max else np.inf)
        flat_index = int(np.argmax(masked) if use_max else np.argmin(masked))
        row_index, _phase_index = np.unravel_index(flat_index, masked.shape)
        time_s = float(data.values[row_index, 0])
        value = float(values[row_index, _phase_index])
        if not (math.isfinite(time_s) and math.isfinite(value)):
            return
        vertical_offset = 10 if use_max else -14
        vertical_align = "bottom" if use_max else "top"
        ax.annotate(
            self._format_value_with_unit(value, str(policy.get("unit_suffix", ""))),
            xy=(time_s, value),
            xytext=(6, vertical_offset),
            textcoords="offset points",
            color=self.ANNOTATION_COLOUR,
            fontsize=self.FONTSIZE_ANNO,
            ha="left",
            va=vertical_align,
        )

    @staticmethod
    def _format_value_with_unit(value: float, unit_suffix: str) -> str:
        text = f"{value:.1f}".rstrip("0").rstrip(".")
        unit = unit_suffix.strip()
        return f"{text} [{unit}]" if unit else text

    def _expand_ylim_for_peak_annotation(self, ax: plt.Axes, y_text: float, vertical_align: str, y_range: float) -> None:
        bottom, top = ax.get_ylim()
        padding = max(abs(y_range) * self.ANNO_Y_LIMIT_PAD, 1e-9)
        if vertical_align == "bottom" and y_text + padding > top:
            ax.set_ylim(bottom, y_text + padding)
        elif vertical_align == "top" and y_text - padding < bottom:
            ax.set_ylim(y_text - padding, top)

    def _configure_axes(
        self,
        ax: plt.Axes,
        df: WaveformFrame,
        ylim: tuple[float, float],
        policy: dict[str, Any],
        phase_y: list[int] | None = None,
        colors: list[str] | None = None,
        legends_left: bool = False,
    ) -> None:
        phase_y = phase_y or self.PHASE_COLS
        colors = colors or self.PHASE_COLOURS
        ax.set_ylim(ylim)
        ax.set_ylabel(policy["yaxis_label"])
        ax.set_xlabel("Time [s]")
        time_values = df.column_values(0)
        for column_index, color in zip(phase_y, colors):
            ax.plot(
                time_values,
                df.column_values(column_index),
                color=color,
                lw=self.LINEWIDTH_TRACE,
                label=str(df.columns[column_index]),
            )
        ax.grid(True, linewidth=self.LINEWIDTH_GRID, color="gray", linestyle="-", alpha=self.GRID_ALPHA)
        phase_legend = ax.legend(loc="upper left" if legends_left else "upper right", fontsize=self.FONTSIZE_LEGEND)
        ax.add_artist(phase_legend)

    def _finalize_plot(self, out_path: Path, title: str) -> None:
        figure = plt.gcf()
        figure.suptitle(title, fontsize=self.FONTSIZE_TITLE)
        figure.subplots_adjust(top=0.9)
        figure.tight_layout(pad=self.TIGHT_LAYOUT_PAD)
        figure.savefig(out_path, dpi=self.DPI)
        plt.close(figure)
