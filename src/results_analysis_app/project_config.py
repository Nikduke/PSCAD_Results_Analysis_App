from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import math
import re
from typing import Any
from zipfile import BadZipFile


DEFAULT_EVENT_TIMES = {"TOV": 0.02, "SFO": 0.004, "SA": 0.1}


@dataclass(frozen=True)
class VoltageConfig:
    voltage: str
    bus_prefix: str
    um: float


@dataclass(frozen=True)
class ProjectTiming:
    frequency: float | None = None
    final_duration: float | None = None
    switch_type: str = "None"
    frequency_source: str | None = None


def normalize_voltage(value: Any) -> str:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return str(value).strip()
    if not math.isfinite(number) or number <= 0:
        return ""
    return str(int(number)) if number.is_integer() else f"{number:g}"


def is_number(value: Any) -> bool:
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


def _mm_prefix_voltage(bus_prefix: str) -> str:
    match = re.match(
        r"^MM_(\d+(?:\.\d+)?)$",
        str(bus_prefix).strip(),
        flags=re.IGNORECASE,
    )
    return normalize_voltage(match.group(1)) if match else ""


def canonical_voltage_key(value: Any, configs: dict[str, VoltageConfig]) -> str:
    """Map an MM-prefix voltage key to its workbook Un key when unambiguous."""
    voltage = normalize_voltage(value)
    if not voltage or voltage in configs:
        return voltage
    matches = {
        normalize_voltage(config.voltage or key)
        for key, config in configs.items()
        if _mm_prefix_voltage(config.bus_prefix) == voltage
    }
    return next(iter(matches)) if len(matches) == 1 else voltage


def normalize_available_voltages(
    values: Iterable[Any],
    configs: dict[str, VoltageConfig],
) -> list[str]:
    """Use workbook Un labels while retaining prefixes without workbook configs."""
    voltages = {
        canonical_voltage_key(value, configs)
        for value in values
        if normalize_voltage(value)
    }
    voltages.update(
        normalize_voltage(value)
        for value in configs
        if normalize_voltage(value)
    )
    return sorted(voltages, key=lambda value: float(value) if is_number(value) else value)


def normalize_voltage_um_overrides(
    um_overrides: dict[str, float] | None,
    configs: dict[str, VoltageConfig],
) -> dict[str, float]:
    """Move MM-prefix Um overrides to workbook Un keys and reject conflicts."""
    normalized: dict[str, float] = {}
    source_keys: dict[str, str] = {}
    for raw_voltage, raw_um in (um_overrides or {}).items():
        voltage = normalize_voltage(raw_voltage)
        try:
            um = float(raw_um)
        except (TypeError, ValueError):
            continue
        if not voltage or not math.isfinite(um) or um <= 0:
            continue

        matches = {
            normalize_voltage(config.voltage or key)
            for key, config in configs.items()
            if _mm_prefix_voltage(config.bus_prefix) == voltage
        }
        if voltage in configs:
            target = voltage
        elif len(matches) > 1:
            raise ValueError(
                f"Um override key {raw_voltage!r} matches more than one configured "
                "nominal voltage: "
                f"{', '.join(sorted(matches, key=float))}."
            )
        elif matches:
            target = next(iter(matches))
        else:
            target = voltage

        previous = normalized.get(target)
        if previous is not None and not math.isclose(
            previous,
            um,
            rel_tol=0.0,
            abs_tol=1e-9,
        ):
            raise ValueError(
                f"Conflicting Um overrides for {target} kV: "
                f"{source_keys[target]!r}={previous:g} and {raw_voltage!r}={um:g}."
            )
        normalized[target] = um
        source_keys[target] = str(raw_voltage)
    return normalized


def input_data_workbook(project_root: str | Path) -> Path | None:
    root = Path(project_root).resolve()
    matches = sorted(root.glob("Input_Data_PSCAD*.xlsx"))
    return matches[0] if matches else None


def _positive_number(value: Any) -> float | None:
    if isinstance(value, str):
        match = re.search(r"\d+(?:\.\d+)?", value)
        value = match.group(0) if match else value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _switch_type(value: Any) -> str:
    """Return the project switch type, using ``None`` for a blank cell."""
    text = str(value or "").strip()
    return text or "None"


def load_project_timing(project_root: str | Path) -> ProjectTiming:
    workbook_path = input_data_workbook(project_root)
    if workbook_path is None:
        return ProjectTiming()

    try:
        from openpyxl import load_workbook

        workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    except (OSError, BadZipFile, KeyError, ValueError):
        return ProjectTiming()

    try:
        if "Input_Data" not in workbook.sheetnames:
            return ProjectTiming()
        sheet = workbook["Input_Data"]
        values: dict[str, float] = {}
        for label, value in sheet.iter_rows(
            min_col=1,
            max_col=2,
            values_only=True,
        ):
            key = str(label or "").strip().casefold()
            if key not in {"frequency", "final duration"}:
                continue
            number = _positive_number(value)
            if number is not None:
                values[key] = number
        frequency = values.get("frequency") or _positive_number(sheet["B16"].value)
        return ProjectTiming(
            frequency=frequency,
            final_duration=values.get("final duration"),
            switch_type=_switch_type(sheet["B5"].value),
            frequency_source="Input_Data!B16" if frequency is not None else None,
        )
    finally:
        workbook.close()


def load_project_frequency(project_root: str | Path) -> float | None:
    return load_project_timing(project_root).frequency


def automatic_time_major(x_max: float | None) -> float | None:
    """Return a readable major interval close to one tenth of the time range."""
    if x_max is None or not math.isfinite(x_max) or x_max <= 0:
        return None
    target = x_max / 10.0
    exponent = math.floor(math.log10(target))
    scale = 10.0**exponent
    step = min((1.0, 2.0, 2.5, 5.0, 10.0), key=lambda value: abs(value * scale - target))
    return float(f"{step * scale:.12g}")


def discover_voltage_prefixes(project_root: str | Path) -> dict[str, str]:
    root = Path(project_root).resolve()
    return discover_voltage_prefixes_from_files(sorted((root / "Case_folder").rglob("*.inf")))


def discover_voltage_prefixes_from_files(inf_paths: Iterable[str | Path]) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for raw_path in inf_paths:
        path = Path(raw_path)
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in re.finditer(r'Group="(MM_(\d+(?:\.\d+)?))[^"]*"', text, flags=re.IGNORECASE):
            voltage = normalize_voltage(match.group(2))
            if voltage:
                prefixes.setdefault(voltage, match.group(1))
    return prefixes


def load_voltage_configs(
    project_root: str | Path,
    um_overrides: dict[str, float] | None = None,
    discovered_prefixes: dict[str, str] | None = None,
) -> dict[str, VoltageConfig]:
    workbook_path = input_data_workbook(project_root)
    configs: dict[str, VoltageConfig] = {}
    if workbook_path is not None:
        try:
            from openpyxl import load_workbook

            workbook = load_workbook(workbook_path, read_only=True, data_only=True)
        except (OSError, BadZipFile, KeyError, ValueError):
            workbook = None

        if workbook is not None:
            try:
                if "MM_blocks" in workbook.sheetnames:
                    sheet = workbook["MM_blocks"]
                    header_row = next(sheet.iter_rows(min_row=1, max_row=1), None)
                    if header_row is not None:
                        headers = {
                            str(cell.value).strip().casefold(): index
                            for index, cell in enumerate(header_row, start=1)
                            if cell.value is not None
                        }
                        group_col = headers.get("group")
                        un_col = headers.get("un")
                        um_col = headers.get("um")
                        if group_col is not None and um_col is not None:
                            for row in sheet.iter_rows(min_row=2):
                                group = str(row[group_col - 1].value or "").strip()
                                match = re.match(r"^(MM_(\d+(?:\.\d+)?))", group, flags=re.IGNORECASE)
                                voltage = normalize_voltage(row[un_col - 1].value) if un_col is not None else ""
                                if not voltage and match:
                                    voltage = normalize_voltage(match.group(2))
                                if not voltage:
                                    continue
                                try:
                                    um = float(row[um_col - 1].value)
                                except (TypeError, ValueError):
                                    continue
                                if not math.isfinite(um) or um <= 0:
                                    continue
                                bus_prefix = match.group(1) if match else f"MM_{voltage}"
                                configs.setdefault(voltage, VoltageConfig(voltage, bus_prefix, um))
            finally:
                workbook.close()

    overrides = normalize_voltage_um_overrides(um_overrides, configs)
    if overrides:
        if any(voltage not in configs for voltage in overrides):
            prefixes = (
                discovered_prefixes
                if discovered_prefixes is not None
                else discover_voltage_prefixes(project_root)
            )
        else:
            prefixes = {}
        override_configs: dict[str, VoltageConfig] = {}
        for voltage, um in overrides.items():
            bus_prefix = configs.get(
                voltage,
                VoltageConfig(voltage, prefixes.get(voltage, f"MM_{voltage}"), um),
            ).bus_prefix
            override_configs[voltage] = VoltageConfig(voltage, bus_prefix, um)
        return {**configs, **override_configs}

    return configs


def discover_voltage_data(
    project_root: str | Path,
    inf_paths: Iterable[str | Path] | None = None,
    um_overrides: dict[str, float] | None = None,
) -> tuple[list[str], dict[str, VoltageConfig]]:
    """Discover voltage keys and their existing workbook/override settings together."""
    root = Path(project_root).resolve()
    paths = (
        sorted(Path(path) for path in inf_paths)
        if inf_paths is not None
        else sorted((root / "Case_folder").rglob("*.inf"))
    )
    prefixes = discover_voltage_prefixes_from_files(paths)
    configs = load_voltage_configs(root, um_overrides=um_overrides, discovered_prefixes=prefixes)
    found = set(prefixes) | set(configs)
    return normalize_available_voltages(found, configs), configs
