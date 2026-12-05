from __future__ import annotations

import io
import sqlite3
import time

import numpy as np
import pandas as pd


def _run_data():
    frame = pd.DataFrame(
        {
            "Max_A": [1.1, 2.2],
            "Max_B": [1.3, 2.4],
            "MM_name": ["MM_66_A", "MM_66_A"],
            "Case": ["C1-1", "C1-1"],
        },
        index=np.array([0.0, 0.002]),
    )
    frame.index.name = "Time (s)"
    sustained = [
        {
            "result": {
                "case": "C1",
                "run": 1,
                "mm_name": "MM_66_A",
                "voltage": "66",
            }
        }
    ]
    high_voltage = [
        {
            "Case": "C1",
            "Run": 1,
            "MM_name": "MM_66_A",
            "Measurement": "LGp",
            "Max_abs": 600.0,
        }
    ]
    return ([
        ("LGp", frame),
        ("__Sustained_SDPF__", sustained),
    ], high_voltage)


def test_project_incremental_cache_setting_defaults_on_and_is_project_local(tmp_path) -> None:
    from results_analysis_app import storage

    first = tmp_path / "first"
    second = tmp_path / "second"

    assert storage.project_incremental_run_data_enabled(first)
    assert storage.project_incremental_run_data_enabled(second)

    storage.set_project_incremental_run_data_enabled(first, False)

    assert not storage.project_incremental_run_data_enabled(first)
    assert storage.project_incremental_run_data_enabled(second)
    assert storage.load_project_analysis_cache(first)["settings"] == {
        storage.PROJECT_DATA_CACHE_SETTING: False
    }


def test_run_data_cache_round_trips_and_rejects_stale_source(tmp_path) -> None:
    from results_analysis_app.envelope_data_cache import RunDataCache

    run_data = _run_data()
    with RunDataCache(tmp_path) as cache:
        cache.put("66\0Case_folder/C1/C1_r00001.inf", "calc-1", "source-1", run_data)

    with RunDataCache(tmp_path) as cache:
        restored = cache.get(
            "66\0Case_folder/C1/C1_r00001.inf",
            "calc-1",
            "source-1",
        )
        stale = cache.get(
            "66\0Case_folder/C1/C1_r00001.inf",
            "calc-1",
            "source-2",
        )

    assert restored is not None
    entries, high_voltage = restored
    assert [measurement for measurement, _value in entries] == [
        "LGp",
        "__Sustained_SDPF__",
    ]
    restored_frame = entries[0][1]
    assert isinstance(restored_frame, pd.DataFrame)
    np.testing.assert_allclose(restored_frame["Max_A"].to_numpy(), [1.1, 2.2], rtol=1e-6)
    assert restored_frame["MM_name"].tolist() == ["MM_66_A", "MM_66_A"]
    assert high_voltage == run_data[1]
    assert stale is None


def test_run_data_cache_preserves_float64_time_and_value_precision() -> None:
    from results_analysis_app.envelope_data_cache import _decode_run_data, _encode_run_data

    frame = pd.DataFrame(
        {
            "Max_A": [123.456789, 987.654321],
            "Max_B": [222.345678, 876.543219],
            "MM_name": ["MM_66_A", "MM_66_A"],
            "Case": ["C1-1", "C1-1"],
        },
        index=np.array([0.000000123456789, 0.0020000123456789], dtype=np.float64),
    )
    frame.index.name = "Time (s)"
    run_data = ([("LGp", frame)], [])

    payload = _encode_run_data(run_data)
    with np.load(io.BytesIO(payload), allow_pickle=False) as archive:
        assert archive["time_0"].dtype == np.dtype(np.float64)
        assert archive["values_0"].dtype == np.dtype(np.float64)

    restored_entries, _high_voltage = _decode_run_data(payload)
    restored = restored_entries[0][1]
    assert isinstance(restored, pd.DataFrame)
    pd.testing.assert_frame_equal(restored, frame)


def test_run_data_cache_preserves_resonance_vlim_boundary() -> None:
    from results_analysis_app.envelope_data_cache import _decode_run_data, _encode_run_data
    from results_analysis_app.resonance_checks import (
        POST_EVENT_STRESS,
        ResonanceSettings,
        analyze_records,
        records_from_entries,
    )

    frame = pd.DataFrame(
        {
            "Max_A": np.full(11, 100.000001, dtype=np.float64),
            "MM_name": ["MM_66_A"] * 11,
            "Case": ["C1-1"] * 11,
        },
        index=np.arange(0.0, 0.11, 0.01, dtype=np.float64),
    )
    frame.index.name = "Time (s)"
    run_data = ([("LGp", frame)], [])

    restored_entries, _high_voltage = _decode_run_data(_encode_run_data(run_data))
    restored_frame = restored_entries[0][1]
    assert isinstance(restored_frame, pd.DataFrame)
    settings = ResonanceSettings(
        enabled_checks=(POST_EVENT_STRESS,),
        auto_release=False,
        manual_analysis_start=0.04,
        limit_multiplier=1.0,
        rolling_min_samples=1,
        rolling_p95_window=0.01,
    )
    event_times = {"SFO": 0.0, "TOV": 0.0}

    source_results = analyze_records(
        records_from_entries("Full", "66", "LGp", 100.0, [("LGp", frame)]),
        settings,
        event_times,
    )
    cached_results = analyze_records(
        records_from_entries("Full", "66", "LGp", 100.0, [("LGp", restored_frame)]),
        settings,
        event_times,
    )

    assert len(source_results) == 1
    assert len(cached_results) == 1
    source_result = source_results[0]
    cached_result = cached_results[0]
    assert source_result.metrics == cached_result.metrics
    assert source_result.rank_key == cached_result.rank_key
    assert source_result.main_metric == cached_result.main_metric
    np.testing.assert_array_equal(source_result.time, cached_result.time)
    np.testing.assert_array_equal(source_result.envelope, cached_result.envelope)
    np.testing.assert_array_equal(source_result.smooth, cached_result.smooth)


def test_run_data_cache_version_invalidates_prior_representation(tmp_path, monkeypatch) -> None:
    from results_analysis_app import envelope_data_cache, voltage_envelope
    from results_analysis_app.envelope_data_cache import RunDataCache
    from results_analysis_app.sustained_sdpf import SustainedSDPFSettings

    signature_arguments = (
        "66",
        "MM_66",
        72.5,
        5.0,
        0.0001,
        0.5,
        60.0,
        SustainedSDPFSettings(),
        None,
        60.0,
    )
    current_version = envelope_data_cache.CACHE_VERSION
    assert current_version == 2
    current_signature = voltage_envelope._run_data_cache_signature(*signature_arguments)

    monkeypatch.setattr(envelope_data_cache, "CACHE_VERSION", current_version - 1)
    previous_signature = voltage_envelope._run_data_cache_signature(*signature_arguments)
    assert previous_signature != current_signature

    cache_key = "66\0Case_folder/C1/C1_r00001.inf"
    with RunDataCache(tmp_path) as cache:
        cache.put(cache_key, previous_signature, "source", _run_data())
        monkeypatch.setattr(envelope_data_cache, "CACHE_VERSION", current_version)

        assert cache.get(cache_key, current_signature, "source") is None
        # Even a direct lookup using the old signature rejects its old-format payload.
        assert cache.get(cache_key, previous_signature, "source") is None

        cache.put(cache_key, current_signature, "source", _run_data())
        assert cache.get(cache_key, current_signature, "source") is not None
        assert cache.get(cache_key, previous_signature, "source") is None


def test_run_data_cache_prunes_removed_source_runs(tmp_path) -> None:
    from results_analysis_app.envelope_data_cache import RunDataCache

    run_data = _run_data()
    with RunDataCache(tmp_path) as cache:
        cache.put("keep", "calc", "source", run_data)
        cache.put("remove", "calc", "source", run_data)
        cache.prune({"keep"})

    with RunDataCache(tmp_path) as cache:
        assert cache.get("keep", "calc", "source") is not None
        assert cache.get("remove", "calc", "source") is None

    with RunDataCache(tmp_path) as cache:
        cache.prune(set())

    with RunDataCache(tmp_path) as cache:
        assert cache.get("keep", "calc", "source") is None


def test_corrupt_run_data_cache_is_treated_as_a_miss(tmp_path) -> None:
    from results_analysis_app.envelope_data_cache import RunDataCache

    with RunDataCache(tmp_path) as cache:
        cache.put("corrupt", "calc", "source", _run_data())

    with sqlite3.connect(tmp_path / ".state" / "envelope_data.sqlite3") as connection:
        connection.execute(
            "UPDATE run_data_cache SET payload = ? WHERE cache_key = ?",
            (b"not an npz archive", "corrupt"),
        )
        connection.commit()

    with RunDataCache(tmp_path) as cache:
        assert cache.get("corrupt", "calc", "source") is None


def test_cached_run_data_reapplies_bus_and_high_voltage_filters(tmp_path) -> None:
    from results_analysis_app import voltage_envelope
    from results_analysis_app.exclusions import ExclusionMatcher, ExclusionRule

    def frame(bus: str) -> pd.DataFrame:
        result = pd.DataFrame(
            {"Max_A": [1.0], "MM_name": [bus], "Case": ["C1-1"]},
            index=np.array([0.0]),
        )
        result.index.name = "Time (s)"
        return result

    inf_path = tmp_path / "C1_r00001.inf"
    cached = {
        inf_path: (
            [
                ("LGp", frame("MM_66_A")),
                ("LLp", frame("MM_66_A")),
                ("LGp", frame("MM_66_B")),
                ("LLp", frame("MM_66_B")),
            ],
            [
                {
                    "Case": "C1",
                    "Run": 1,
                    "MM_name": "MM_66_A",
                    "Measurement": "LGp",
                }
            ],
        )
    }

    filtered = voltage_envelope._filter_cached_run_data(
        cached,
        "66",
        ExclusionMatcher([ExclusionRule(bus="MM_66_B")]),
        set(),
    )
    entries, high_voltage = filtered[inf_path]
    assert [value["MM_name"].iloc[0] for _measurement, value in entries] == []
    assert high_voltage[0]["MM_name"] == "MM_66_A"

    included = voltage_envelope._filter_cached_run_data(
        cached,
        "66",
        ExclusionMatcher(),
        {voltage_envelope._high_voltage_key("66", "C1", 1, "MM_66_A")},
    )
    entries, high_voltage = included[inf_path]
    assert [value["MM_name"].iloc[0] for _measurement, value in entries] == [
        "MM_66_A",
        "MM_66_A",
        "MM_66_B",
        "MM_66_B",
    ]
    assert high_voltage == []


def test_settings_checkbox_persists_project_cache_choice(monkeypatch, tmp_path) -> None:
    from PySide6 import QtWidgets

    from results_analysis_app import settings_dialog, storage
    from results_analysis_app.main_window import MainWindow
    from results_analysis_app.models import AppSession

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    project = str(tmp_path.resolve())
    session = AppSession.default()
    session.add_project(project)
    monkeypatch.setattr(storage, "load_autosave", lambda: session)
    monkeypatch.setattr(storage, "save_autosave", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(MainWindow, "refresh_project_scans", lambda *_args, **_kwargs: None)
    window = MainWindow()
    try:
        window._select_project_path(project)
        observed: list[tuple[bool, bool]] = []
        dashboard_csv_observed: list[tuple[bool, bool]] = []

        def dialog_exec(dialog) -> int:
            check = next(
                check
                for check in dialog.findChildren(QtWidgets.QCheckBox)
                if check.text() == "Cache analyzed run data"
            )
            observed.append((check.isEnabled(), check.isChecked()))
            check.setChecked(len(observed) != 1)
            dashboard_csv_check = dialog.findChild(
                QtWidgets.QCheckBox, "envelopeDashboardCsvCheck"
            )
            assert dashboard_csv_check is not None
            dashboard_csv_observed.append(
                (dashboard_csv_check.isEnabled(), dashboard_csv_check.isChecked())
            )
            dashboard_csv_check.setChecked(len(dashboard_csv_observed) == 1)
            return QtWidgets.QDialog.DialogCode.Accepted

        monkeypatch.setattr(QtWidgets.QDialog, "exec", dialog_exec)
        settings_dialog.edit_settings(window)
        settings_dialog.edit_settings(window)

        assert observed == [(True, True), (True, False)]
        assert dashboard_csv_observed == [(True, False), (True, True)]
        assert storage.project_incremental_run_data_enabled(project)
        assert session.envelope_dashboard_csv_enabled_by_project[project] is False
    finally:
        window.close()
        app.processEvents()


def test_envelope_build_uses_project_cache_and_can_bypass_it(tmp_path, monkeypatch) -> None:
    from pathlib import Path

    from results_analysis_app import envelope_data_cache, storage, voltage_envelope
    from results_analysis_app.models import ScopeEntry
    from results_analysis_app.project_config import ProjectTiming, VoltageConfig

    project = tmp_path / "Project"
    run_dir = project / "Case_folder" / "CaseA"
    run_dir.mkdir(parents=True)
    inf_path = run_dir / "C1_r00001.inf"
    out_path = run_dir / "C1_r00001_01.out"
    inf_path.write_text("descriptor", encoding="utf-8")
    out_path.write_text("waveform", encoding="utf-8")

    class InlineExecutor:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _tb) -> bool:
            return False

    class DummyExcelApp:
        def __enter__(self):
            return object()

        def __exit__(self, _exc_type, _exc, _tb) -> bool:
            return False

    monkeypatch.setattr(voltage_envelope, "ProcessPoolExecutor", InlineExecutor)
    monkeypatch.setattr(voltage_envelope, "excel_app", DummyExcelApp)
    monkeypatch.setattr(voltage_envelope, "autofit_workbook", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(voltage_envelope, "_read_stat_files", lambda *_args, **_kwargs: pd.DataFrame())
    monkeypatch.setattr(voltage_envelope, "_read_inf_descriptor_cache", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(voltage_envelope, "_selected_inf_paths", lambda *_args, **_kwargs: [inf_path])

    observed_cache_arguments = []

    def fake_build(*_args, **kwargs):
        observed_cache_arguments.append(kwargs["cached_run_data"])
        scope = _args[1][0]
        workbook = project / "Voltage_envelope" / scope.folder / "MM_66.xlsx"
        workbook.parent.mkdir(parents=True, exist_ok=True)
        workbook.write_bytes(b"workbook")
        ranked_values = np.arange(11, dtype=float)
        frame = pd.DataFrame(
            {
                "Max_A": ranked_values + 1.0,
                "Max_B": ranked_values + 2.0,
                "MM_name": ["MM_66_A"] * len(ranked_values),
                "Case": ["C1-1"] * len(ranked_values),
            },
            index=ranked_values * 0.002,
        )
        frame.index.name = "Time (s)"
        dashboard_fragments = []
        if kwargs["dashboard_csv_temp_dir"] is not None:
            dashboard_fragments = voltage_envelope._write_dashboard_csv_fragments(
                kwargs["dashboard_csv_temp_dir"],
                _args[5],
                scope.folder,
                [("LGp", frame)],
                _args[14],
                _args[11],
                _args[18],
            )
        return voltage_envelope._VoltageBuildResult(
            [],
            [],
            [workbook],
            cache_updates={inf_path: ([("LGp", frame)], [])},
            dashboard_csv_fragments=dashboard_fragments,
        )

    monkeypatch.setattr(voltage_envelope, "_build_voltage_workbooks", fake_build)
    common = {
        "envelope_workers": 1,
        "project_timing": ProjectTiming(frequency=50.0, final_duration=0.1),
        "voltage_configs": {"66": VoltageConfig("66", "MM_66", 72.5)},
        "nonconv_cases": [],
        "build_charts": False,
    }

    current_cache_version = envelope_data_cache.CACHE_VERSION
    current_calculation_version = voltage_envelope.ENVELOPE_CALCULATION_VERSION
    assert current_cache_version == 2
    assert current_calculation_version == 2
    monkeypatch.setattr(envelope_data_cache, "CACHE_VERSION", current_cache_version - 1)
    monkeypatch.setattr(
        voltage_envelope,
        "ENVELOPE_CALCULATION_VERSION",
        current_calculation_version - 1,
    )
    voltage_envelope.build_voltage_envelopes(project, [ScopeEntry.full()], ["66"], **common)
    assert not (project / "Dashboards" / "Envelope" / "Full").exists()
    assert observed_cache_arguments[0] == {}
    assert storage.project_envelope_data_cache_path(project).is_file()

    # Updating both versions forces the old stage manifest and run-data row to miss.
    monkeypatch.setattr(envelope_data_cache, "CACHE_VERSION", current_cache_version)
    monkeypatch.setattr(
        voltage_envelope,
        "ENVELOPE_CALCULATION_VERSION",
        current_calculation_version,
    )
    voltage_envelope.build_voltage_envelopes(project, [ScopeEntry.full()], ["66"], **common)
    assert observed_cache_arguments[1] == {}

    skip_messages: list[str] = []
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        log=skip_messages.append,
        **common,
    )
    assert len(observed_cache_arguments) == 2
    assert any("Skipping unchanged envelope build" in message for message in skip_messages)

    dashboard_dir = project / "Dashboards" / "Envelope" / "Full"
    peak_path = dashboard_dir / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        create_dashboard_csvs=True,
        **common,
    )
    assert inf_path in observed_cache_arguments[2]
    assert peak_path.is_file()
    peak_frame = pd.read_csv(peak_path)

    peak_path.unlink()
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        create_dashboard_csvs=True,
        **common,
    )
    assert inf_path in observed_cache_arguments[3]
    assert peak_path.is_file()
    pd.testing.assert_frame_equal(pd.read_csv(peak_path), peak_frame)

    manual_peak_bytes = b"manual replacement companion"
    peak_path.write_bytes(manual_peak_bytes)
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        create_dashboard_csvs=True,
        **common,
    )
    assert inf_path in observed_cache_arguments[4]
    assert peak_path.is_file()
    assert peak_path.read_bytes() == manual_peak_bytes
    assert storage.load_project_analysis_cache(project)["envelope"]["artifacts"][
        "run_envelope_peaks_status_by_scope"
    ] == {"Full": "preserved_unmanaged"}

    # Disabling dashboard CSV creation keeps existing artifacts untouched and
    # takes the validated presentation-refresh path without rebuilding runs.
    build_calls = len(observed_cache_arguments)
    saved_peak_bytes = peak_path.read_bytes()
    original_file_manifest_entry = voltage_envelope._file_manifest_entry

    def reject_peak_file_stat(root, path):
        if Path(path).name == voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME:
            raise AssertionError("toggle-off path touched the peak companion")
        return original_file_manifest_entry(root, path)

    monkeypatch.setattr(
        voltage_envelope, "_file_manifest_entry", reject_peak_file_stat
    )
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        **common,
    )
    monkeypatch.setattr(
        voltage_envelope, "_file_manifest_entry", original_file_manifest_entry
    )
    assert len(observed_cache_arguments) == build_calls
    assert peak_path.read_bytes() == saved_peak_bytes

    # Once the manually replaced file is removed, re-enabling regenerates the
    # missing companion from valid per-run data.
    peak_path.unlink()
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        create_dashboard_csvs=True,
        **common,
    )
    assert inf_path in observed_cache_arguments[5]
    assert peak_path.is_file()
    pd.testing.assert_frame_equal(pd.read_csv(peak_path), peak_frame)

    include_scope = ScopeEntry(name="Only C1", mode="include", tokens=["C1"])
    voltage_envelope.build_voltage_envelopes(project, [include_scope], ["66"], **common)
    assert inf_path in observed_cache_arguments[6]
    # Restore this scope as the current manifest owner before the unsupported
    # grid rebuild checks safe invalidation of the generated companion.
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        create_dashboard_csvs=True,
        **common,
    )
    assert inf_path in observed_cache_arguments[7]

    unsupported_messages: list[str] = []
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        create_dashboard_csvs=True,
        envelope_time_step=0.003,
        log=unsupported_messages.append,
        **common,
    )
    assert not peak_path.exists()
    assert len(
        [message for message in unsupported_messages if "peaks not generated" in message]
    ) == 1
    assert (dashboard_dir / "LGp.csv").is_file()
    assert (dashboard_dir / "LLp.csv").is_file()

    storage.set_project_incremental_run_data_enabled(project, False)
    exclude_scope = ScopeEntry(name="No C2", mode="exclude", tokens=["C2"])
    voltage_envelope.build_voltage_envelopes(project, [exclude_scope], ["66"], **common)
    assert observed_cache_arguments[9] is None

    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        create_dashboard_csvs=True,
        **common,
    )
    dashboard_dir = project / "Dashboards" / "Envelope" / "Full"
    lg_dashboard = pd.read_csv(dashboard_dir / "LGp.csv")
    assert len(lg_dashboard) == 11
    assert set(lg_dashboard["Case"]) == {"C1"}
    assert pd.read_csv(dashboard_dir / "LLp.csv").empty
    assert peak_path.is_file()


def test_warm_envelope_build_is_faster_and_keeps_outputs_equivalent(tmp_path, monkeypatch) -> None:
    """Exercise the build orchestration and measure the cache's saved source work.

    The controlled delay represents expensive waveform/source decoding.  The
    assertion is deliberately relative to the same process, while output
    bytes and source-call counts provide the correctness checks.
    """

    from results_analysis_app import storage, voltage_envelope
    from results_analysis_app.models import ScopeEntry
    from results_analysis_app.project_config import ProjectTiming, VoltageConfig

    project = tmp_path / "Project"
    run_dir = project / "Case_folder" / "CaseA"
    run_dir.mkdir(parents=True)
    inf_path = run_dir / "C1_r00001.inf"
    out_path = run_dir / "C1_r00001_01.out"
    inf_path.write_text("descriptor", encoding="utf-8")
    out_path.write_text("waveform", encoding="utf-8")

    class InlineExecutor:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _tb) -> bool:
            return False

    class DummyExcelApp:
        def __enter__(self):
            return object()

        def __exit__(self, _exc_type, _exc, _tb) -> bool:
            return False

    monkeypatch.setattr(voltage_envelope, "ProcessPoolExecutor", InlineExecutor)
    monkeypatch.setattr(voltage_envelope, "excel_app", DummyExcelApp)
    monkeypatch.setattr(voltage_envelope, "autofit_workbook", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(voltage_envelope, "_read_stat_files", lambda *_args, **_kwargs: pd.DataFrame())
    monkeypatch.setattr(voltage_envelope, "_read_inf_descriptor_cache", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(voltage_envelope, "_selected_inf_paths", lambda *_args, **_kwargs: [inf_path])

    # Keep the run-data cache in the hot path while disabling the separate
    # complete-envelope manifest, which would otherwise skip the whole stage.
    monkeypatch.setattr(voltage_envelope, "_envelope_manifest_payload", lambda *_args, **_kwargs: None)

    source_reads: list[str] = []
    run_data = _run_data()

    def fake_build(*_args, **kwargs):
        cached_run_data = kwargs["cached_run_data"]
        if cached_run_data:
            restored = cached_run_data[inf_path]
        else:
            source_reads.append(str(inf_path))
            time.sleep(0.15)
            restored = run_data

        scope = _args[1][0]
        workbook = project / "Voltage_envelope" / scope.folder / "MM_66.xlsx"
        workbook.parent.mkdir(parents=True, exist_ok=True)
        workbook.write_bytes(b"stable-workbook-output")
        return voltage_envelope._VoltageBuildResult(
            [],
            [],
            [workbook],
            cache_updates={} if cached_run_data else {inf_path: restored},
        )

    monkeypatch.setattr(voltage_envelope, "_build_voltage_workbooks", fake_build)
    common = {
        "envelope_workers": 1,
        "project_timing": ProjectTiming(frequency=50.0, final_duration=0.1),
        "voltage_configs": {"66": VoltageConfig("66", "MM_66", 72.5)},
        "nonconv_cases": [],
        "build_charts": False,
    }

    started = time.perf_counter()
    voltage_envelope.build_voltage_envelopes(project, [ScopeEntry.full()], ["66"], **common)
    cold_seconds = time.perf_counter() - started
    output_path = project / "Voltage_envelope" / ScopeEntry.full().folder / "MM_66.xlsx"
    cold_output = output_path.read_bytes()

    started = time.perf_counter()
    voltage_envelope.build_voltage_envelopes(project, [ScopeEntry.full()], ["66"], **common)
    warm_seconds = time.perf_counter() - started
    warm_output = output_path.read_bytes()

    speedup_percent = (cold_seconds - warm_seconds) / cold_seconds * 100.0
    print(
        "incremental cache benchmark: "
        f"cold={cold_seconds:.3f}s warm={warm_seconds:.3f}s "
        f"speedup={speedup_percent:.1f}% source_reads={len(source_reads)}"
    )

    assert storage.project_envelope_data_cache_path(project).is_file()
    assert source_reads == [str(inf_path)]
    assert warm_output == cold_output
    assert warm_seconds < cold_seconds
    assert speedup_percent > 0.0
