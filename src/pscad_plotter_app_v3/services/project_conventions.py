"""PSCAD filename and statistic-file conventions shared by plot workflows."""

from __future__ import annotations

import re
from pathlib import Path
from collections.abc import Sequence


RUN_PATTERN = re.compile(r"^(?P<case>.+?)_r(?P<run>\d+)$", re.IGNORECASE)
MANUAL_RUN_PATTERN = re.compile(r"^(?P<base>.+?)(?:_r\d+)?_m(?P<run>\d+)(?:_.+)?$", re.IGNORECASE)
FAULT_CODE_LABELS = {
    "0": "No fault",
    "1": "AG",
    "4": "ABG",
    "7": "ABCG",
    "8": "AB",
    "11": "ABC",
}
KNOWN_FAULT_LABELS = set(FAULT_CODE_LABELS.values()) | {"No fault"}
ALL_FAULTS_LABEL = "All faults"
PREFERRED_STATISTIC_FILE_NAMES = ("statistic_01.out", "statistic_0001.out")

__all__ = [
    "ALL_FAULTS_LABEL",
    "FAULT_CODE_LABELS",
    "KNOWN_FAULT_LABELS",
    "case_run_from_inf_path",
    "find_stat_file",
    "find_stat_files",
    "normalize_fault_label",
    "normalize_fault_raw",
    "parse_case_run_from_stem",
    "parse_manual_run_from_stem",
    "parse_stat_rows",
    "pni_case_name_from_path",
    "resolve_inf_path_for_group",
    "safe_float",
]


def find_stat_file(directory: Path) -> Path | None:
    """Choose the deterministic statistic file used for run fault labels."""
    if not directory.exists():
        return None
    for name in PREFERRED_STATISTIC_FILE_NAMES:
        preferred = directory / name
        if preferred.is_file():
            return preferred
    candidates = [
        path
        for path in directory.iterdir()
        if path.is_file() and path.name.lower().startswith("statistic") and path.suffix.lower() == ".out"
    ]
    if not candidates:
        return None
    return sorted(candidates, key=_stat_file_sort_key)[0]


def find_stat_files(directory: Path) -> list[Path]:
    """Return every statistic file directly in one PSCAD output directory."""
    if not directory.exists():
        return []
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file()
        and path.name.lower().startswith("statistic")
        and path.suffix.lower() == ".out"
    )


def _stat_file_sort_key(path: Path) -> tuple[int, str]:
    name = path.name.lower()
    try:
        preferred_index = PREFERRED_STATISTIC_FILE_NAMES.index(name)
    except ValueError:
        preferred_index = len(PREFERRED_STATISTIC_FILE_NAMES)
    return preferred_index, name


def parse_case_run_from_stem(stem: str) -> tuple[str, int] | None:
    """Parse a standard PSCAD ``<case>_r<run>`` filename stem."""
    match = RUN_PATTERN.match(stem)
    if not match:
        return None
    return match.group("case"), int(match.group("run"))


def pni_case_name_from_path(path: Path) -> str | None:
    """Return the logical case folder for a nested PNI subsystem output path."""
    resolved = Path(path)
    for case_folder in resolved.parents:
        if case_folder.name.casefold() != "case_folder":
            continue
        try:
            parts = resolved.relative_to(case_folder).parts
        except ValueError:
            return None
        # Standard PSCAD outputs live directly in Case_folder/<output-dir>.
        # PNI outputs add another directory level per subsystem project.
        return parts[0] if len(parts) >= 3 else None
    return None


def case_run_from_inf_path(
    inf_path: Path,
    *,
    pni_case_mode: bool = False,
) -> tuple[str, int]:
    """Return the logical case/run for a standard or enabled PNI layout."""
    parsed = parse_case_run_from_stem(inf_path.stem)
    if parsed is None:
        raise ValueError(f"Cannot read case/run from {inf_path.name}")
    if pni_case_mode:
        logical_case = pni_case_name_from_path(inf_path)
        if logical_case:
            return logical_case, parsed[1]
    return parsed


def resolve_inf_path_for_group(
    source: Path | Sequence[Path],
    group_label: str,
) -> Path:
    """Choose the PNI subsystem INF that contains a requested MM group."""
    if isinstance(source, Path):
        return source
    candidates = [Path(path) for path in source]
    if not candidates:
        raise FileNotFoundError(f"No .inf files available for {group_label}")
    from pscad_plotter_app_v3.services.waveform_io import parse_inf_descriptors

    matches: list[Path] = []
    for path in candidates:
        try:
            descriptors = parse_inf_descriptors(path)
        except (OSError, ValueError):
            continue
        if any(item.Group.casefold() == group_label.casefold() for item in descriptors):
            matches.append(path)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise FileNotFoundError(
            f"No PNI subsystem .inf file contains MM group '{group_label}'"
        )
    paths = ", ".join(path.name for path in matches[:3])
    raise ValueError(
        f"MM group '{group_label}' appears in multiple PNI subsystem .inf files: {paths}"
    )


def parse_manual_run_from_stem(stem: str, project_stem: str) -> tuple[str, int] | None:
    """Parse a manual-project run stem using its project filename convention."""
    parsed = _parse_manual_single_run_stem(stem, project_stem)
    if parsed is not None:
        return parsed
    return _parse_manual_multi_run_stem(stem, project_stem)


def _parse_manual_single_run_stem(stem: str, project_stem: str) -> tuple[str, int] | None:
    if stem.lower() == project_stem.lower():
        return project_stem, 1
    simple_run_match = re.match(rf"^{re.escape(project_stem)}_r(?P<run>\d+)$", stem, re.IGNORECASE)
    if not simple_run_match:
        return None
    return project_stem, int(simple_run_match.group("run"))


def _parse_manual_multi_run_stem(stem: str, project_stem: str) -> tuple[str, int] | None:
    match = MANUAL_RUN_PATTERN.match(stem)
    if not match:
        return None
    return project_stem, int(match.group("run"))


def safe_float(value) -> float | None:
    """Parse a statistic/catalog number, rejecting blank and NaN values."""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, float):
        try:
            if value != value:
                return None
        except TypeError:
            pass
    try:
        result = float(value)
        if result != result:
            return None
        return result
    except (TypeError, ValueError):
        return None


def normalize_fault_raw(value) -> str:
    """Normalize a raw numeric or textual fault code for cache/report use."""
    if value is None:
        return "0"
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped.lower() == "none":
            return "0"
        integer_decimal = re.fullmatch(r"([+-]?\d+)\.0+", stripped)
        if integer_decimal:
            return str(int(integer_decimal.group(1)))
        if re.fullmatch(r"[+-]?\d+", stripped):
            return str(int(stripped))
        return stripped
    if isinstance(value, float):
        try:
            if value != value:
                return "0"
        except TypeError:
            pass
    try:
        float_value = float(value)
        if float_value != float_value:
            return "0"
    except (TypeError, ValueError):
        float_value = None
    if isinstance(value, (int, float)) and float(value).is_integer():
        return str(int(value))
    return str(value)


def normalize_fault_label(value, *, no_fault_label: str = "No fault") -> str:
    """Map a normalized raw fault code to its human-readable PSCAD label."""
    raw = normalize_fault_raw(value)
    if raw == "0":
        return no_fault_label
    return FAULT_CODE_LABELS.get(raw, raw)


def parse_stat_rows(stat_path: Path) -> list[dict[str, object]]:
    """Parse run/fault/event rows from a PSCAD statistic output file."""
    rows: list[dict[str, object]] = []
    header_tokens: list[str] | None = None
    with stat_path.open("r", encoding="utf-8", errors="ignore") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            normalized = re.sub(r"\s+", " ", stripped)
            if normalized.lower().startswith("run #") or normalized.lower().startswith("run#"):
                header_tokens = normalized.replace("Run #", "Run#").replace("run #", "Run#").replace("run#", "Run#").split()
                continue
            if "Statistical Summary" in normalized:
                break
            if header_tokens is None:
                continue
            parts = normalized.split()
            if len(parts) < len(header_tokens):
                continue
            row_map = {header_tokens[index]: parts[index] for index in range(len(header_tokens))}
            try:
                run_number = int(row_map["Run#"])
            except ValueError:
                continue

            header_lookup = {token.lower(): token for token in header_tokens}

            def row_value(
                *candidates: str,
                _header_lookup: dict[str, str] = header_lookup,
                _row_map: dict[str, str] = row_map,
            ) -> str | None:
                for candidate in candidates:
                    key = _header_lookup.get(candidate.lower())
                    if key:
                        return _row_map.get(key)
                return None

            event_times = {
                "a": safe_float(row_value("Tswitch_a", "T_sw_a", "Event_a", "Event_time_a")),
                "b": safe_float(row_value("Tswitch_b", "T_sw_b", "Event_b", "Event_time_b")),
                "c": safe_float(row_value("Tswitch_c", "T_sw_c", "Event_c", "Event_time_c")),
            }
            event_times = {phase: value for phase, value in event_times.items() if value is not None}
            event_time = safe_float(row_value("Tswitch", "T_sw", "Event", "Event_time"))
            if event_time is None:
                event_time = safe_float(row_value("Tswitch_a", "Tswitch_b", "Tswitch_c", "T_sw_a"))
            fault_value = row_value("Fault_type", "Fault", "FaultType", "Fault_code")
            fault_label = normalize_fault_label(fault_value)

            if fault_label not in KNOWN_FAULT_LABELS and len(parts) >= 4:
                legacy_event_time = safe_float(parts[2])
                legacy_fault_value = parts[3]
                legacy_fault_label = normalize_fault_label(legacy_fault_value)
                if legacy_fault_label in KNOWN_FAULT_LABELS:
                    event_time = legacy_event_time
                    event_times = {}
                    fault_value = legacy_fault_value
                    fault_label = legacy_fault_label

            fault_text = "" if fault_value is None else str(fault_value).strip()
            fault_metadata_missing = not fault_text or fault_text.casefold() == "nan"

            rows.append(
                {
                    "run_number": run_number,
                    "fault_raw": normalize_fault_raw(fault_value),
                    "fault_label": fault_label,
                    "fault_metadata_missing": fault_metadata_missing,
                    "event_time_s": event_time,
                    "event_times_s": event_times,
                }
            )
    return rows
