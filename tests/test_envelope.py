from __future__ import annotations


def test_project_timing_reads_input_data_labels(tmp_path) -> None:
    from openpyxl import Workbook

    from results_analysis_app.project_config import load_project_timing

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Input_Data"
    sheet.append(["Parameter", "Value"])
    sheet.append(["Frequency", 60])
    sheet.append(["Final duration", 0.5])
    workbook.save(tmp_path / "Input_Data_PSCAD_test.xlsx")
    workbook.close()

    timing = load_project_timing(tmp_path)

    assert timing.frequency == 60.0
    assert timing.final_duration == 0.5


def test_project_scan_cache_keeps_project_timing(tmp_path) -> None:
    from openpyxl import Workbook

    from results_analysis_app import project_scan_cache, scanner

    (tmp_path / "Case_folder").mkdir()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Input_Data"
    sheet.append(["Frequency", 60])
    sheet.append(["Final duration", 0.75])
    workbook.save(tmp_path / "Input_Data_PSCAD_test.xlsx")
    workbook.close()
    project_path = str(tmp_path.resolve())
    cache_path = tmp_path / "cache.json"

    scan = scanner.scan_project(tmp_path)
    project_scan_cache.update_project_scans(
        {project_path: scan},
        [project_path],
        (450.0, 250.0),
        cache_path,
    )
    cached = project_scan_cache.cached_scan(
        project_scan_cache.load(cache_path),
        project_path,
        (450.0, 250.0),
    )

    assert cached is not None
    assert cached.project_frequency == 60.0
    assert cached.final_duration == 0.75


def test_envelope_descriptor_cache_deduplicates_identical_inf(tmp_path, monkeypatch) -> None:
    from results_analysis_app import voltage_envelope

    inf_content = 'PGB(1) Desc="MM_66_LGp_A" Group="MM_66_BUS1" Units="kV"\n'
    inf_one = tmp_path / "C1_r00001.inf"
    inf_two = tmp_path / "C2_r00001.inf"
    inf_one.write_text(inf_content, encoding="utf-8")
    inf_two.write_text(inf_content, encoding="utf-8")

    original_parser = voltage_envelope.parse_inf_descriptors
    parse_count = 0

    def counting_parser(path):
        nonlocal parse_count
        parse_count += 1
        return original_parser(path)

    monkeypatch.setattr(voltage_envelope, "parse_inf_descriptors", counting_parser)
    cache = voltage_envelope._read_inf_descriptor_cache([inf_one, inf_two], 2, None)

    assert parse_count == 1
    assert cache[inf_one] is cache[inf_two]


def test_output_tree_does_not_precreate_generated_plot_folders(tmp_path) -> None:
    from results_analysis_app.actions import ensure_output_tree
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    ensure_output_tree(project, [ScopeEntry.full()])

    assert (project / "Voltage_envelope" / "Full").is_dir()
    assert (project / "Reports" / "Full").is_dir()
    assert (project / "Plots" / "Plot_batch").is_dir()
    assert not (project / "Plots" / "Generated").exists()


def test_envelope_dashboard_csvs_group_by_case_and_bus_and_combine_voltages(
    tmp_path,
) -> None:
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry

    def run_frame(case, run, bus, phase_a, phase_b):
        frame = pd.DataFrame(
            {
                "Max_A": phase_a,
                "Max_B": phase_b,
                "MM_name": [bus, bus],
                "Case": [f"{case}-{run}", f"{case}-{run}"],
            },
            index=pd.Index([0.0, 0.1], name="Time (s)"),
        )
        return frame

    statistics = pd.DataFrame(
        [
            {"Case": "C1", "Run#": 1, "Fault_type": "BG"},
            {"Case": "C1", "Run#": 2, "Fault_type": "AG"},
            {"Case": "C2", "Run#": 1, "Fault_type": "AB"},
        ]
    )
    fragments_dir = tmp_path / "fragments"
    fragments_dir.mkdir()
    voltage_66 = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        "Full",
        [
            ("LGp", run_frame("C1", 1, "MM_66_A", [1.0, 8.0], [5.0, 2.0])),
            ("LGp", run_frame("C1", 2, "MM_66_A", [7.0, 2.0], [3.0, 9.0])),
            ("LLp", run_frame("C1", 1, "MM_66_A", [11.0, 18.0], [15.0, 12.0])),
            ("LLp", run_frame("C1", 2, "MM_66_A", [17.0, 12.0], [13.0, 19.0])),
        ],
        statistics,
        0.1,
        None,
    )
    voltage_161 = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "161",
        "Full",
        [
            ("LGp", run_frame("C2", 1, "MM_161_B", [4.0, 6.0], [3.0, 2.0])),
            ("LLp", run_frame("C2", 1, "MM_161_B", [14.0, 16.0], [13.0, 12.0])),
        ],
        statistics,
        0.1,
        None,
    )

    project = tmp_path / "Project"
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        [ScopeEntry.full()],
        [*voltage_66, *voltage_161],
        None,
        None,
    )

    dashboard_folder = project / "Dashboards" / "Envelope" / "Full"
    assert set(outputs) == {
        dashboard_folder / "LGp.csv",
        dashboard_folder / "LLp.csv",
    }
    lg = pd.read_csv(dashboard_folder / "LGp.csv")
    assert list(lg.columns) == voltage_envelope.DASHBOARD_ENVELOPE_HEADERS
    assert len(lg) == 4
    c1 = lg[lg["Case"] == "C1"].reset_index(drop=True)
    assert c1["Max_all"].tolist() == [9.0, 3.0]
    assert c1["Run"].tolist() == [2, 2]
    assert c1["Fault_type"].tolist() == ["AG", "AG"]
    assert c1["MM_name_all"].tolist() == ["MM_66_A", "MM_66_A"]
    assert set(lg["Case"]) == {"C1", "C2"}
    assert set(lg.loc[lg["Case"] == "C2", "MM_name_all"]) == {"MM_161_B"}
    assert len(pd.read_csv(dashboard_folder / "LLp.csv")) == 4
    def cancel_write():
        raise RuntimeError("cancelled")

    try:
        voltage_envelope._write_dashboard_csv_outputs(
            project,
            [ScopeEntry.full()],
            [*voltage_66, *voltage_161],
            None,
            cancel_write,
        )
    except RuntimeError as exc:
        assert str(exc) == "cancelled"
    else:
        raise AssertionError("dashboard CSV writing should honor cancellation")
    assert not list(dashboard_folder.glob(".*.tmp"))


def test_run_envelope_peak_companion_matches_dashboard_contract(tmp_path) -> None:
    import csv
    import gzip

    import numpy as np
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry
    from pscad_plotter_app_v3.services.project_conventions import case_run_from_inf_path

    def run_frame(case, run, mm_id, offset, count=11):
        values = np.arange(count, dtype=float) + offset
        return pd.DataFrame(
            {
                "Max_A": values,
                "Max_B": values + 20.0,
                "Max_C": np.full(len(values), np.nan),
                "MM_name": [mm_id] * len(values),
                "Case": [f"{case}-{run}"] * len(values),
            },
            index=pd.Index(np.arange(len(values)) * 0.002, name="Time (s)"),
        )

    fragments_dir = tmp_path / "fragments"
    fragments_dir.mkdir()
    pni_members = [
        tmp_path
        / "Case_folder"
        / "PNI-Case"
        / "HKW.if15_x86"
        / "HKW_r00002.inf",
        tmp_path
        / "Case_folder"
        / "PNI-Case"
        / "STR_A.if15_x86"
        / "STR_A_r00002.inf",
    ]
    pni_logical_keys = [
        case_run_from_inf_path(path, pni_case_mode=True) for path in pni_members
    ]
    assert pni_logical_keys == [("PNI-Case", 2), ("PNI-Case", 2)]
    fragments = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        "Full",
        [
            # Ordinary layout: preserve a hyphenated case name and merge the
            # two per-run phase sources using the native ranked-envelope rule.
            ("LGp", run_frame("Grid-Case", 1, "MM_66_A", 0.16)),
            ("LGp", run_frame("Grid-Case", 1, "MM_66_A", 10.16)),
            ("LLp", run_frame("Grid-Case", 1, "MM_66_A", 100.16)),
            ("LGp", run_frame("Grid-Case", 1, "MM_66_B", 200.16)),
            ("LLp", run_frame("Grid-Case", 7, "MM_66_A", 300.16)),
            # PNI subsystem members with the same logical Case/Run/MM produce
            # one companion row.
            ("LGp", run_frame(*pni_logical_keys[0], "MM_66_PNI", 400.16)),
            ("LGp", run_frame(*pni_logical_keys[1], "MM_66_PNI", 410.16)),
            ("LGp", run_frame("Grid-Case", 7, "MM_66_SHORT", 500.16, count=3)),
            ("LLp", run_frame("Grid-Case", 7, "MM_66_UNRANKED", 600.16, count=2)),
        ],
        pd.DataFrame(
            [{"Case": "Grid-Case", "Run#": 1, "Fault_type": "AG"}]
        ),
        0.002,
        None,
    )
    peak_fragment = next(
        fragment
        for fragment in fragments
        if fragment[1] == voltage_envelope.RUN_ENVELOPE_PEAK_FRAGMENT
    )
    assert peak_fragment[3] == 5

    project = tmp_path / "Project"
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        [ScopeEntry.full()],
        fragments,
        None,
        None,
        include_run_envelope_peaks=True,
    )
    output_dir = project / "Dashboards" / "Envelope" / "Full"
    peak_path = output_dir / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    assert set(outputs) == {
        output_dir / "LGp.csv",
        output_dir / "LLp.csv",
        peak_path,
    }
    with gzip.open(peak_path, "rt", encoding="utf-8", newline="") as stream:
        assert next(csv.reader(stream)) == voltage_envelope.DASHBOARD_PEAK_HEADERS
    peaks = pd.read_csv(peak_path)
    assert list(peaks.columns) == voltage_envelope.DASHBOARD_PEAK_HEADERS
    assert len(peaks) == 5
    assert not peaks.duplicated(["Case", "Run", "MM_ID"]).any()

    ordinary = peaks.set_index(["Case", "Run", "MM_ID"])
    assert ordinary.loc[("Grid-Case", 1, "MM_66_A"), "Fault_type"] == "AG"
    assert ordinary.loc[("Grid-Case", 1, "MM_66_A"), "LG_SFO_kV_peak"] == 38.2
    assert ordinary.loc[("Grid-Case", 1, "MM_66_A"), "LG_TOV_kV_peak"] == 30.2
    assert ordinary.loc[("Grid-Case", 1, "MM_66_A"), "LL_SFO_kV_peak"] == 128.2
    assert ordinary.loc[("Grid-Case", 1, "MM_66_A"), "LL_TOV_kV_peak"] == 120.2
    assert pd.isna(ordinary.loc[("Grid-Case", 1, "MM_66_B"), "LL_SFO_kV_peak"])
    assert ordinary.loc[("Grid-Case", 1, "MM_66_B"), "Fault_type"] == "AG"
    assert pd.isna(ordinary.loc[("Grid-Case", 7, "MM_66_A"), "LG_SFO_kV_peak"])
    assert ordinary.loc[("Grid-Case", 7, "MM_66_A"), "LL_SFO_kV_peak"] == 328.2
    assert ordinary.loc[("Grid-Case", 7, "MM_66_SHORT"), "LG_SFO_kV_peak"] == 520.2
    assert pd.isna(ordinary.loc[("Grid-Case", 7, "MM_66_SHORT"), "LG_TOV_kV_peak"])
    assert ordinary.loc[("PNI-Case", 2, "MM_66_PNI"), "LG_SFO_kV_peak"] == 438.2
    assert pd.isna(ordinary.loc[("PNI-Case", 2, "MM_66_PNI"), "Fault_type"])
    assert ("Grid-Case", 7, "MM_66_UNRANKED") not in ordinary.index

    for source_dfs in (
        [
            run_frame(*pni_logical_keys[0], "MM_66_PNI", 400.16),
            run_frame(*pni_logical_keys[1], "MM_66_PNI", 410.16),
        ],
        [run_frame("Grid-Case", 7, "MM_66_SHORT", 500.16, count=3)],
        [run_frame("Grid-Case", 7, "MM_66_SHORT", 500.16, count=2)],
    ):
        reference = voltage_envelope._final_envelope(
            source_dfs, pd.DataFrame(), 0.002
        )
        expected = tuple(
            (
                float(reference["Max_all"].iloc[rank])
                if len(reference) > rank
                and np.isfinite(reference["Max_all"].iloc[rank])
                else None
            )
            for rank in (
                voltage_envelope.RUN_ENVELOPE_PEAK_SFO_INDEX,
                voltage_envelope.RUN_ENVELOPE_PEAK_TOV_INDEX,
            )
        )
        assert voltage_envelope._dashboard_rank_peak_values(source_dfs) == expected


def test_empty_run_peak_scope_keeps_base_outputs_and_records_skip(tmp_path) -> None:
    import gzip

    import numpy as np
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    output_dir = project / "Dashboards" / "Envelope" / "Full"
    output_dir.mkdir(parents=True)
    old_lg = output_dir / "LGp.csv"
    old_ll = output_dir / "LLp.csv"
    old_peak = output_dir / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    old_lg.write_text("old LGp", encoding="utf-8")
    old_ll.write_text("old LLp", encoding="utf-8")
    old_peak.write_bytes(gzip.compress(b"previous app output"))
    voltage_envelope._write_envelope_manifest(
        project,
        "old-signature",
        [old_lg, old_ll, old_peak],
        return_outputs=[old_lg, old_ll],
        artifacts={
            "dashboard_csv_outputs": [
                voltage_envelope._relative_project_path(project, path)
                for path in (old_lg, old_ll, old_peak)
            ],
            "run_envelope_peaks_status_by_scope": {"Full": "written"},
        },
        calculation_outputs=[old_lg, old_ll, old_peak],
    )

    fragments_dir = tmp_path / "empty-fragments"
    fragments_dir.mkdir()
    fragments = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        "Full",
        [],
        pd.DataFrame(),
        0.002,
        None,
    )
    messages: list[str] = []
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        [ScopeEntry.full()],
        fragments,
        messages.append,
        None,
        include_run_envelope_peaks=True,
    )
    assert set(outputs) == {old_lg, old_ll}
    assert not old_peak.exists()
    assert "no usable ranked LGp/LLp metrics" in " ".join(messages)
    assert pd.read_csv(old_lg).empty
    assert pd.read_csv(old_ll).empty

    artifacts = {
        "dashboard_csv_outputs": [
            voltage_envelope._relative_project_path(project, path)
            for path in outputs
        ],
        "run_envelope_peaks_status_by_scope": {"Full": "no_eligible_peaks"},
    }
    voltage_envelope._write_envelope_manifest(
        project,
        "empty-peak-signature",
        outputs,
        return_outputs=outputs,
        artifacts=artifacts,
        calculation_outputs=outputs,
    )
    assert voltage_envelope._envelope_manifest_matches(
        project, "empty-peak-signature", validate_run_peak_output=True
    ) == outputs

    unmanaged_project = tmp_path / "Unmanaged"
    unmanaged_dir = unmanaged_project / "Dashboards" / "Envelope" / "Full"
    unmanaged_dir.mkdir(parents=True)
    unmanaged_peak = unmanaged_dir / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    unmanaged_bytes = gzip.compress(b"user supplied")
    unmanaged_peak.write_bytes(unmanaged_bytes)
    unmanaged_messages: list[str] = []
    voltage_envelope._write_dashboard_csv_outputs(
        unmanaged_project,
        [ScopeEntry.full()],
        fragments,
        unmanaged_messages.append,
        None,
        include_run_envelope_peaks=True,
    )
    assert unmanaged_peak.read_bytes() == unmanaged_bytes
    assert "ownership could not be verified" in " ".join(unmanaged_messages)

    values = np.arange(11, dtype=float) + 30.0
    frame = pd.DataFrame(
        {
            "Max_A": values,
            "Max_B": values - 2.0,
            "MM_name": ["MM_66_USER"] * len(values),
            "Case": ["Grid-Case-1"] * len(values),
        },
        index=pd.Index(np.arange(len(values)) * 0.002, name="Time (s)"),
    )
    supported_fragments_dir = tmp_path / "supported-fragments"
    supported_fragments_dir.mkdir()
    supported_fragments = voltage_envelope._write_dashboard_csv_fragments(
        supported_fragments_dir,
        "66",
        "Full",
        [("LGp", frame), ("LLp", frame)],
        pd.DataFrame(),
        0.002,
        None,
    )
    peak_status_by_scope: dict[str, str] = {}
    supported_outputs = voltage_envelope._write_dashboard_csv_outputs(
        unmanaged_project,
        [ScopeEntry.full()],
        supported_fragments,
        unmanaged_messages.append,
        None,
        include_run_envelope_peaks=True,
        peak_status_by_scope=peak_status_by_scope,
    )
    assert set(supported_outputs) == {
        unmanaged_dir / "LGp.csv",
        unmanaged_dir / "LLp.csv",
    }
    assert peak_status_by_scope == {"Full": "preserved_unmanaged"}
    assert unmanaged_peak.read_bytes() == unmanaged_bytes
    assert "is not an unchanged manifest-owned output" in " ".join(
        unmanaged_messages
    )

    voltage_envelope._write_envelope_manifest(
        unmanaged_project,
        "unmanaged-collision",
        supported_outputs,
        return_outputs=supported_outputs,
        artifacts={
            "dashboard_csv_outputs": [
                voltage_envelope._relative_project_path(unmanaged_project, path)
                for path in supported_outputs
            ],
            "run_envelope_peaks_status_by_scope": peak_status_by_scope,
        },
        calculation_outputs=supported_outputs,
    )
    assert voltage_envelope._envelope_manifest_matches(
        unmanaged_project,
        "unmanaged-collision",
        validate_run_peak_output=True,
    ) == supported_outputs
    unmanaged_peak.unlink()
    assert voltage_envelope._envelope_manifest_matches(
        unmanaged_project,
        "unmanaged-collision",
        validate_run_peak_output=True,
    ) is None


def test_dashboard_peak_manifest_tracks_mixed_scope_outputs(tmp_path) -> None:
    import numpy as np
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    full_scope = ScopeEntry.full()
    empty_scope = ScopeEntry(name="Empty", mode="include", tokens=["missing"])
    values = np.arange(11, dtype=float) + 40.0
    frame = pd.DataFrame(
        {
            "Max_A": values,
            "MM_name": ["MM_66_A"] * len(values),
            "Case": ["Grid-Case-1"] * len(values),
        },
        index=pd.Index(np.arange(len(values)) * 0.002, name="Time (s)"),
    )
    fragments_dir = tmp_path / "fragments"
    fragments_dir.mkdir()
    fragments = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        full_scope.folder,
        [("LGp", frame), ("LLp", frame)],
        pd.DataFrame(),
        0.002,
        None,
    )
    fragments.extend(
        voltage_envelope._write_dashboard_csv_fragments(
            fragments_dir,
            "66-empty",
            empty_scope.folder,
            [],
            pd.DataFrame(),
            0.002,
            None,
        )
    )
    peak_status_by_scope: dict[str, str] = {}
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        [full_scope, empty_scope],
        fragments,
        None,
        None,
        include_run_envelope_peaks=True,
        peak_status_by_scope=peak_status_by_scope,
    )
    assert peak_status_by_scope == {
        full_scope.folder: "written",
        empty_scope.folder: "no_eligible_peaks",
    }
    assert (
        project
        / "Dashboards"
        / "Envelope"
        / full_scope.folder
        / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    ).is_file()
    assert not (
        project
        / "Dashboards"
        / "Envelope"
        / empty_scope.folder
        / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    ).exists()

    artifacts = {
        "dashboard_csv_outputs": [
            voltage_envelope._relative_project_path(project, path)
            for path in outputs
        ],
        "run_envelope_peaks_status_by_scope": peak_status_by_scope,
    }
    voltage_envelope._write_envelope_manifest(
        project,
        "mixed-scopes",
        outputs,
        return_outputs=outputs,
        artifacts=artifacts,
        calculation_outputs=outputs,
    )
    payload = voltage_envelope._envelope_manifest_payload(
        project, "mixed-scopes", validate_run_peak_output=True
    )
    assert payload is not None
    assert set(
        voltage_envelope._envelope_manifest_matches(
            project, "mixed-scopes", validate_run_peak_output=True
        )
        or []
    ) == set(outputs)
    assert voltage_envelope._refresh_cached_presentation(
        project,
        payload,
        ["66"],
        [full_scope, empty_scope],
        {"x_max": None, "x_major": None},
        None,
        None,
        False,
        False,
        None,
        {"width": 5.0, "height": 3.0},
        False,
        True,
        True,
        None,
        None,
        "mixed-scopes",
        "refreshed-presentation",
    ) == []
    refreshed = voltage_envelope._envelope_manifest_payload(
        project, "mixed-scopes", validate_run_peak_output=True
    )
    assert refreshed is not None
    assert (
        refreshed["artifacts"]["run_envelope_peaks_status_by_scope"]
        == peak_status_by_scope
    )


def test_replaced_manifest_owned_peak_is_preserved_for_supported_mixed_scopes(
    tmp_path,
) -> None:
    import gzip

    import numpy as np
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    scopes = [
        ScopeEntry.full(),
        ScopeEntry(name="Selected", mode="include", tokens=["Grid-Case"]),
    ]
    fragments_dir = tmp_path / "fragments"

    def make_fragments(offset):
        fragments_dir.mkdir(exist_ok=True)
        frame = pd.DataFrame(
            {
                "Max_A": np.arange(11, dtype=float) + offset,
                "MM_name": ["MM_66_A"] * 11,
                "Case": ["Grid-Case-1"] * 11,
            },
            index=pd.Index(np.arange(11) * 0.002, name="Time (s)"),
        )
        result = []
        for index, scope in enumerate(scopes):
            scope_fragments_dir = fragments_dir / str(index)
            scope_fragments_dir.mkdir(parents=True, exist_ok=True)
            result.extend(
                voltage_envelope._write_dashboard_csv_fragments(
                    scope_fragments_dir,
                    "66",
                    scope.folder,
                    [("LGp", frame), ("LLp", frame)],
                    pd.DataFrame(),
                    0.002,
                    None,
                )
            )
        return result

    def save_manifest(signature, outputs, statuses):
        voltage_envelope._write_envelope_manifest(
            project,
            signature,
            outputs,
            return_outputs=outputs,
            artifacts={
                "dashboard_csv_outputs": [
                    voltage_envelope._relative_project_path(project, path)
                    for path in outputs
                ],
                "run_envelope_peaks_status_by_scope": statuses,
            },
            calculation_outputs=outputs,
        )

    initial_statuses: dict[str, str] = {}
    initial_outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        scopes,
        make_fragments(40.0),
        None,
        None,
        include_run_envelope_peaks=True,
        peak_status_by_scope=initial_statuses,
    )
    assert initial_statuses == {scope.folder: "written" for scope in scopes}
    save_manifest("before-user-replacement", initial_outputs, initial_statuses)

    selected_peak = (
        project
        / "Dashboards"
        / "Envelope"
        / scopes[1].folder
        / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    )
    original_record = voltage_envelope._managed_run_peak_output_record(
        project, scopes[1].folder
    )
    assert original_record is not None
    user_bytes = gzip.compress(b"user supplied replacement " * 40)
    selected_peak.write_bytes(user_bytes)
    assert voltage_envelope._file_manifest_entry(project, selected_peak) != original_record

    messages: list[str] = []
    refreshed_statuses: dict[str, str] = {}
    refreshed_outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        scopes,
        make_fragments(140.0),
        messages.append,
        None,
        include_run_envelope_peaks=True,
        peak_status_by_scope=refreshed_statuses,
    )
    expected_selected_outputs = {
        project / "Dashboards" / "Envelope" / scopes[1].folder / "LGp.csv",
        project / "Dashboards" / "Envelope" / scopes[1].folder / "LLp.csv",
    }
    full_peak = (
        project
        / "Dashboards"
        / "Envelope"
        / scopes[0].folder
        / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    )
    assert refreshed_statuses == {
        scopes[0].folder: "written",
        scopes[1].folder: "preserved_unmanaged",
    }
    assert expected_selected_outputs.issubset(set(refreshed_outputs))
    assert full_peak in refreshed_outputs
    assert pd.read_csv(full_peak).loc[0, "LG_SFO_kV_peak"] == 148.0
    assert selected_peak.read_bytes() == user_bytes
    assert voltage_envelope._managed_run_peak_output_record(project, scopes[1].folder) is None
    assert "fingerprint no longer matches the manifest" in " ".join(messages)

    save_manifest("after-user-replacement", refreshed_outputs, refreshed_statuses)
    payload = voltage_envelope._envelope_manifest_payload(
        project, "after-user-replacement", validate_run_peak_output=True
    )
    assert payload is not None
    assert voltage_envelope._envelope_manifest_matches(
        project, "after-user-replacement", validate_run_peak_output=True
    ) is not None
    assert voltage_envelope._refresh_cached_presentation(
        project,
        payload,
        ["66"],
        scopes,
        {"x_max": None, "x_major": None},
        None,
        None,
        False,
        False,
        None,
        {"width": 5.0, "height": 3.0},
        False,
        True,
        True,
        None,
        None,
        "after-user-replacement",
        "presentation-refresh",
    ) == []


def test_unsupported_grid_preserves_replaced_manifest_peak_and_base_outputs(
    tmp_path,
) -> None:
    import gzip

    import numpy as np
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    scope = ScopeEntry.full()
    output_dir = project / "Dashboards" / "Envelope" / scope.folder
    frame = pd.DataFrame(
        {
            "Max_A": np.arange(11, dtype=float) + 20.0,
            "MM_name": ["MM_66_A"] * 11,
            "Case": ["Grid-Case-1"] * 11,
        },
        index=pd.Index(np.arange(11) * 0.002, name="Time (s)"),
    )
    fragments_dir = tmp_path / "fragments"
    fragments_dir.mkdir()
    supported_fragments = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        scope.folder,
        [("LGp", frame), ("LLp", frame)],
        pd.DataFrame(),
        0.002,
        None,
    )
    initial_statuses: dict[str, str] = {}
    initial_outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        [scope],
        supported_fragments,
        None,
        None,
        include_run_envelope_peaks=True,
        peak_status_by_scope=initial_statuses,
    )
    voltage_envelope._write_envelope_manifest(
        project,
        "before-unsupported-rebuild",
        initial_outputs,
        return_outputs=initial_outputs,
        artifacts={
            "dashboard_csv_outputs": [
                voltage_envelope._relative_project_path(project, path)
                for path in initial_outputs
            ],
            "run_envelope_peaks_status_by_scope": initial_statuses,
        },
        calculation_outputs=initial_outputs,
    )

    peak_path = output_dir / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    user_bytes = gzip.compress(b"manual file retained on unsupported grid" * 30)
    peak_path.write_bytes(user_bytes)
    unsupported_fragments_dir = fragments_dir / "unsupported"
    unsupported_fragments_dir.mkdir()
    unsupported_fragments = voltage_envelope._write_dashboard_csv_fragments(
        unsupported_fragments_dir,
        "66",
        scope.folder,
        [("LGp", frame), ("LLp", frame)],
        pd.DataFrame(),
        0.003,
        None,
    )
    messages: list[str] = []
    statuses: dict[str, str] = {}
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        [scope],
        unsupported_fragments,
        messages.append,
        None,
        invalidate_missing_run_envelope_peaks=True,
        peak_status_by_scope=statuses,
    )
    assert set(outputs) == {output_dir / "LGp.csv", output_dir / "LLp.csv"}
    assert statuses == {scope.folder: "preserved_unmanaged"}
    assert peak_path.read_bytes() == user_bytes
    assert voltage_envelope._managed_run_peak_output_record(project, scope.folder) is None
    assert "ownership could not be verified" in " ".join(messages)

    voltage_envelope._write_envelope_manifest(
        project,
        "unsupported-after-user-replacement",
        outputs,
        return_outputs=outputs,
        artifacts={
            "dashboard_csv_outputs": [
                voltage_envelope._relative_project_path(project, path)
                for path in outputs
            ],
            "run_envelope_peaks_status_by_scope": statuses,
        },
        calculation_outputs=outputs,
    )
    payload = voltage_envelope._envelope_manifest_payload(
        project,
        "unsupported-after-user-replacement",
        validate_run_peak_output=True,
    )
    assert payload is not None
    assert voltage_envelope._refresh_cached_presentation(
        project,
        payload,
        ["66"],
        [scope],
        {"x_max": None, "x_major": None},
        None,
        None,
        False,
        False,
        None,
        {"width": 5.0, "height": 3.0},
        False,
        True,
        False,
        None,
        None,
        "unsupported-after-user-replacement",
        "unsupported-presentation-refresh",
    ) == []


def test_run_envelope_peaks_use_filtered_entries_and_skip_unsupported_grid(
    tmp_path,
) -> None:
    import csv
    import gzip

    import numpy as np
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.exclusions import ExclusionMatcher, ExclusionRule
    from results_analysis_app.models import ScopeEntry

    def run_frame(mm_id):
        values = np.arange(11, dtype=float) + 1.0
        frame = pd.DataFrame(
            {
                "Max_A": values,
                "MM_name": [mm_id] * len(values),
                "Case": ["Grid-Case-5"] * len(values),
            },
            index=pd.Index(np.arange(len(values)) * 0.002, name="Time (s)"),
        )
        return frame

    project = tmp_path / "Project"
    inf_path = project / "Case_folder" / "Grid-Case" / "Grid-Case_r00005.inf"
    inf_path.parent.mkdir(parents=True)
    inf_path.write_text("descriptor", encoding="utf-8")
    run_data = {
        inf_path: (
            [
                ("LGp", run_frame("MM_66_A")),
                ("LLp", run_frame("MM_66_A")),
                ("LGp", run_frame("MM_66_B")),
            ],
            [],
        )
    }
    filtered = voltage_envelope._filter_cached_run_data(
        run_data,
        "66",
        ExclusionMatcher([ExclusionRule(bus="MM_66_B")]),
        set(),
    )
    entries, _high_voltage, _sustained = voltage_envelope._entries_for_inf_paths(
        [inf_path], filtered
    )

    fragments_dir = tmp_path / "fragments"
    fragments_dir.mkdir()
    fragments = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        "Full",
        entries,
        pd.DataFrame(),
        0.002,
        None,
    )
    peak_fragment = next(
        fragment
        for fragment in fragments
        if fragment[1] == voltage_envelope.RUN_ENVELOPE_PEAK_FRAGMENT
    )
    with peak_fragment[2].open("r", encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [(row["Case"], row["Run"], row["MM_ID"]) for row in rows] == [
        ("Grid-Case", "5", "MM_66_A")
    ]

    screened_run_data = {
        inf_path: (
            run_data[inf_path][0],
            [{"MM_name": "MM_66_A", "Measurement": "LGp"}],
        )
    }
    screened = voltage_envelope._filter_cached_run_data(
        screened_run_data,
        "66",
        ExclusionMatcher(),
        set(),
    )
    screened_entries, _high_voltage, _sustained = voltage_envelope._entries_for_inf_paths(
        [inf_path], screened
    )
    screened_fragments = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        "Full",
        screened_entries,
        pd.DataFrame(),
        0.002,
        None,
    )
    screened_peak_fragment = next(
        fragment
        for fragment in screened_fragments
        if fragment[1] == voltage_envelope.RUN_ENVELOPE_PEAK_FRAGMENT
    )
    with screened_peak_fragment[2].open("r", encoding="utf-8", newline="") as stream:
        screened_rows = list(csv.DictReader(stream))
    assert [(row["Case"], row["Run"], row["MM_ID"]) for row in screened_rows] == [
        ("Grid-Case", "5", "MM_66_B")
    ]

    unsupported_fragments_dir = tmp_path / "unsupported-fragments"
    unsupported_fragments_dir.mkdir()
    unsupported_fragments = voltage_envelope._write_dashboard_csv_fragments(
        unsupported_fragments_dir,
        "66",
        "Full",
        entries,
        pd.DataFrame(),
        0.003,
        None,
    )
    assert all(
        fragment[1] != voltage_envelope.RUN_ENVELOPE_PEAK_FRAGMENT
        for fragment in unsupported_fragments
    )

    unmanaged_project = tmp_path / "Unmanaged"
    unmanaged_dir = unmanaged_project / "Dashboards" / "Envelope" / "Full"
    unmanaged_dir.mkdir(parents=True)
    unmanaged_peak = unmanaged_dir / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    unmanaged_bytes = gzip.compress(b"user supplied")
    unmanaged_peak.write_bytes(unmanaged_bytes)
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        unmanaged_project,
        [ScopeEntry.full()],
        unsupported_fragments,
        None,
        None,
        invalidate_missing_run_envelope_peaks=True,
    )
    assert set(outputs) == {unmanaged_dir / "LGp.csv", unmanaged_dir / "LLp.csv"}
    assert unmanaged_peak.read_bytes() == unmanaged_bytes

    managed_project = tmp_path / "Managed"
    managed_dir = managed_project / "Dashboards" / "Envelope" / "Full"
    managed_dir.mkdir(parents=True)
    managed_lg = managed_dir / "LGp.csv"
    managed_ll = managed_dir / "LLp.csv"
    managed_peak = managed_dir / voltage_envelope.RUN_ENVELOPE_PEAK_FILENAME
    managed_lg.write_text("old LGp", encoding="utf-8")
    managed_ll.write_text("old LLp", encoding="utf-8")
    managed_peak.write_bytes(gzip.compress(b"old generated peaks"))
    voltage_envelope._write_envelope_manifest(
        managed_project,
        "old-signature",
        [managed_lg, managed_ll, managed_peak],
        return_outputs=[managed_lg, managed_ll],
        artifacts={
            "dashboard_csv_outputs": [
                voltage_envelope._relative_project_path(managed_project, path)
                for path in (managed_lg, managed_ll, managed_peak)
            ]
        },
        calculation_outputs=[managed_lg, managed_ll, managed_peak],
    )
    # A later scope-only manifest does not lose ownership of the older
    # generated peak, and a disabled dashboard option does not stat the file.
    voltage_envelope._write_envelope_manifest(
        managed_project,
        "other-scope-signature",
        [],
        return_outputs=[],
        artifacts={"dashboard_csv_outputs": []},
        calculation_outputs=[],
    )
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        managed_project,
        [ScopeEntry.full()],
        unsupported_fragments,
        None,
        None,
        invalidate_missing_run_envelope_peaks=True,
    )
    assert set(outputs) == {managed_lg, managed_ll}
    assert not managed_peak.exists()


def test_refresh_dashboards_finds_nested_workbooks(tmp_path, monkeypatch) -> None:
    from contextlib import nullcontext

    from results_analysis_app import actions

    dashboard_root = tmp_path / "Dashboards"
    top_level = dashboard_root / "Existing.xlsx"
    nested = dashboard_root / "Envelope" / "Full" / "Voltage_envelope_dashboard.xlsm"
    locked = dashboard_root / "Envelope" / "Full" / "~$temporary.xlsx"
    outside = tmp_path / "Not_a_dashboard.xlsx"
    for path in (top_level, nested, locked, outside):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")

    opened: list[str] = []
    class Workbook:
        def RefreshAll(self):
            pass

        def Save(self):
            pass

        def Close(self, **_kwargs):
            pass

    class Workbooks:
        def Open(self, path, **_kwargs):
            opened.append(path)
            return Workbook()

    class Excel:
        def __init__(self):
            self.Workbooks = Workbooks()

        def CalculateUntilAsyncQueriesDone(self):
            pass

    monkeypatch.setattr(actions, "excel_app", lambda: nullcontext(Excel()))
    monkeypatch.setattr(actions.time, "sleep", lambda _seconds: None)

    actions.refresh_dashboards(tmp_path)

    assert opened == [str(nested), str(top_level)]


def test_run_analysis_pipeline_passes_project_dashboard_csv_setting(
    tmp_path, monkeypatch
) -> None:
    from results_analysis_app import actions
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    project.mkdir()
    project_key = str(project.resolve())
    captured: dict[str, object] = {}

    def capture_envelope_build(*_args, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(actions, "build_voltage_envelopes", capture_envelope_build)
    monkeypatch.setattr(actions, "create_plot_batches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(actions, "render_plot_batches", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(actions, "build_reports_from_existing_plots", lambda *_args, **_kwargs: [])

    actions.run_analysis_pipeline(
        [project],
        [ScopeEntry.full()],
        ["66"],
        [],
        envelope_dashboard_csv_enabled_by_project={project_key: True},
    )

    assert captured["envelope_dashboard_csv_enabled_by_project"] == {
        project_key: True
    }


def test_build_envelopes_applies_project_dashboard_csv_setting(
    tmp_path, monkeypatch
) -> None:
    from results_analysis_app import actions
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    project.mkdir()
    project_key = str(project.resolve())
    captured: dict[str, object] = {}

    def capture_build(*_args, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(
        actions.voltage_envelope, "build_voltage_envelopes", capture_build
    )
    actions.build_voltage_envelopes(
        [project],
        [ScopeEntry.full()],
        ["66"],
        envelope_dashboard_csv_enabled_by_project={project_key: True},
    )

    assert captured["create_dashboard_csvs"] is True


def test_run_analysis_pipeline_passes_project_dashboard_mapping_to_reports(
    tmp_path, monkeypatch
) -> None:
    from results_analysis_app import actions
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    project.mkdir()
    project_key = str(project.resolve())
    captured: dict[str, object] = {}

    monkeypatch.setattr(actions, "build_voltage_envelopes", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(actions, "create_plot_batches", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(actions, "render_plot_batches", lambda *_args, **_kwargs: None)

    def capture_reports(*_args, **kwargs):
        captured["dashboard_figure_ids_by_project"] = kwargs[
            "dashboard_figure_ids_by_project"
        ]
        return []

    monkeypatch.setattr(actions, "build_reports_from_existing_plots", capture_reports)

    actions.run_analysis_pipeline(
        [project],
        [ScopeEntry.full()],
        ["66"],
        [],
        dashboard_figure_ids_by_project={project_key: ["dashboard.xlsx|Graphs|1|Figure"]},
    )

    assert captured["dashboard_figure_ids_by_project"] == {
        project_key: ["dashboard.xlsx|Graphs|1|Figure"]
    }


def test_run_analysis_pipeline_reuses_sustained_cache_validation(
    tmp_path, monkeypatch
) -> None:
    from results_analysis_app import actions, sustained_sdpf
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    project.mkdir()
    payload = {"version": sustained_sdpf.RESULT_VERSION}
    validation = sustained_sdpf.SustainedSDPFCacheValidation(
        valid=True,
        shared_manifest_current=True,
    )
    validation_calls = 0
    captured: dict[str, dict[str, object]] = {}

    monkeypatch.setattr(actions, "build_voltage_envelopes", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        actions.sustained_sdpf,
        "load_results",
        lambda *_args, **_kwargs: payload,
    )

    def validate(*_args, **_kwargs):
        nonlocal validation_calls
        validation_calls += 1
        return validation

    monkeypatch.setattr(actions.sustained_sdpf, "validate_result_cache", validate)
    def capture_create(*_args, **kwargs):
        captured["create"] = kwargs
        return []

    def capture_render(*_args, **kwargs):
        captured["render"] = kwargs

    def capture_report(*_args, **kwargs):
        captured["report"] = kwargs
        return []

    monkeypatch.setattr(actions, "create_plot_batches", capture_create)
    monkeypatch.setattr(actions, "render_plot_batches", capture_render)
    monkeypatch.setattr(actions, "build_reports_from_existing_plots", capture_report)

    actions.run_analysis_pipeline(
        [project],
        [ScopeEntry.full()],
        ["66"],
        [],
        sustained_sdpf_settings={"enabled": True, "duration_ms": 30.0},
    )

    assert validation_calls == 1
    for stage in ("create", "render"):
        assert captured[stage]["sustained_cache_validations_by_scope"] == {
            "Full": validation
        }
    assert captured["report"]["sustained_cache_validations_by_project_scope"] == {
        str(project.resolve()): {"Full": validation}
    }


def test_run_analysis_pipeline_reuses_one_rms_catalog_and_selection_set(
    tmp_path, monkeypatch
) -> None:
    from results_analysis_app import actions, analysis_engine, rms_analysis
    from pscad_plotter_app_v3.models import ProjectCatalog
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    project.mkdir()
    project_key = str(project.resolve())
    catalog_context = analysis_engine.PlotterCatalogContext(object(), {}, ProjectCatalog())
    selections = [
        rms_analysis.RMSSelection(
            "LG", "max", "C1", 1, "MM_161_A", 161, 210, 1.3, {}
        )
    ]
    loader_calls = 0
    captured: dict[str, dict[str, object]] = {}
    selected_frequencies: list[float | None] = []

    monkeypatch.setattr(actions, "build_voltage_envelopes", lambda *_args, **_kwargs: [])

    def load_catalog(*_args, **_kwargs):
        nonlocal loader_calls
        loader_calls += 1
        return catalog_context

    monkeypatch.setattr(actions.analysis_engine, "load_plotter_catalog", load_catalog)
    def select_rms_rows(*_args, **kwargs):
        selected_frequencies.append(kwargs.get("frequency_hz"))
        return selections

    monkeypatch.setattr(actions.rms_analysis, "select_rms_rows_from_catalog", select_rms_rows)

    def capture_create(*_args, **kwargs):
        captured["create"] = kwargs
        return []

    def capture_render(*_args, **kwargs):
        captured["render"] = kwargs

    def capture_report(*_args, **kwargs):
        captured["report"] = kwargs
        return []

    monkeypatch.setattr(actions, "create_plot_batches", capture_create)
    monkeypatch.setattr(actions, "render_plot_batches", capture_render)
    monkeypatch.setattr(actions, "build_reports_from_existing_plots", capture_report)

    actions.run_analysis_pipeline(
        [project],
        [ScopeEntry.full()],
        ["161"],
        [],
        rms_settings_by_project={
            project_key: {
                "enabled": True,
                "quantities": ["LG"],
                "elements": ["MM_161_A"],
            }
        },
        project_timing_by_project={project_key: {"frequency": 55.0}},
    )

    assert loader_calls == 1
    assert selected_frequencies == [55.0]
    assert captured["create"]["rms_catalog_context_by_project"][project_key] is catalog_context
    assert captured["render"]["rms_catalog_context_by_project"][project_key] is catalog_context
    assert captured["create"]["rms_selections_by_project"][project_key] == selections
    assert captured["report"]["rms_selections_by_project"][project_key] == selections


def test_plotter_catalog_context_detects_changed_mm_source(tmp_path) -> None:
    from types import SimpleNamespace

    from pscad_plotter_app_v3.models import ProjectCatalog
    from results_analysis_app.analysis_engine import PlotterCatalogContext

    results = tmp_path / "Results"
    results.mkdir()
    source = results / "MM results.csv"
    source.write_text("first\n", encoding="utf-8")
    stat = source.stat()
    context = PlotterCatalogContext(
        SimpleNamespace(results_dir=results),
        {},
        ProjectCatalog(),
        (int(stat.st_size), int(stat.st_mtime_ns)),
    )

    assert context.mm_results_are_current()
    source.write_text("a longer source\n", encoding="utf-8")
    assert not context.mm_results_are_current()


def test_rebuild_envelope_charts_uses_existing_workbooks(tmp_path, monkeypatch) -> None:
    from results_analysis_app import actions
    from results_analysis_app.models import ScopeEntry

    project = tmp_path / "Project"
    envelope_dir = project / "Voltage_envelope" / "Full"
    envelope_dir.mkdir(parents=True)
    input_path = envelope_dir / "MM_66.xlsx"
    input_path.write_bytes(b"placeholder")

    class DummyExcelApp:
        def __enter__(self):
            return object()

        def __exit__(self, _exc_type, _exc, _tb):
            return False

    calls = []

    def fake_create_combined(input_file, output_file, excel, **kwargs):
        calls.append((input_file, output_file, excel, kwargs))
        output_file.write_bytes(b"chart")
        return output_file

    monkeypatch.setattr(actions, "excel_app", DummyExcelApp)
    monkeypatch.setattr(actions, "create_combined_envelope_plot", fake_create_combined)
    project_key = str(project.resolve())

    outputs = actions.rebuild_envelope_charts(
        [project],
        [ScopeEntry.full()],
        ["66", "230"],
        event_times={"SFO": 0.005},
        envelope_chart_x_max_by_project={project_key: 0.7},
        envelope_chart_x_major_by_project={project_key: 0.1},
        envelope_chart_y_limits_by_voltage={"66": {"y_min": 40.0}},
        envelope_chart_show_sa_label=True,
        envelope_chart_top_left_cell="J2",
        envelope_chart_width=800.0,
        envelope_chart_height=400.0,
    )

    assert outputs == [envelope_dir / "MM_66_with_combined_plot.xlsx"]
    assert len(calls) == 1
    assert calls[0][0] == input_path
    assert calls[0][1] == envelope_dir / "MM_66_with_combined_plot.xlsx"
    assert calls[0][3]["axis_limits_override"] == {"x_max": 0.7, "x_major": 0.1}
    assert calls[0][3]["axis_limits_by_voltage"] == {"66": {"y_min": 40.0}}
    assert calls[0][3]["event_times"] == {"SFO": 0.005}
    assert calls[0][3]["show_sa_label"] is True
    assert calls[0][3]["move_labels"] is True
    assert calls[0][3]["chart_top_left_cell"] == "J2"
    assert calls[0][3]["chart_size"] == {"width": 800.0, "height": 400.0}


def test_corrupt_autosave_falls_back_to_default(tmp_path, monkeypatch) -> None:
    from results_analysis_app import storage

    autosave_path = tmp_path / "last_session.json"
    autosave_path.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(storage, "AUTOSAVE_PATH", autosave_path)

    session = storage.load_autosave()

    assert session.projects == []
    assert session.scopes[0].mode == "full"


def test_semantically_malformed_autosave_falls_back_to_valid_defaults(tmp_path, monkeypatch) -> None:
    import json

    from results_analysis_app import storage

    autosave_path = tmp_path / "last_session.json"
    autosave_path.write_text(
        json.dumps(
            {
                "projects": None,
                "scopes": None,
                "events": None,
                "voltages": None,
                "status_cache": None,
                "dashboard_figure_selection": None,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(storage, "AUTOSAVE_PATH", autosave_path)

    session = storage.load_autosave()

    assert session.projects == []
    assert session.scopes[0].mode == "full"
    assert session.events == ["SFO", "TOV", "SA"]


def test_combined_envelope_chart_failure_keeps_previous_output(tmp_path, monkeypatch) -> None:
    import pytest

    from results_analysis_app import envelope_chart

    source = tmp_path / "MM_66.xlsx"
    output = tmp_path / "MM_66_with_combined_plot.xlsx"
    source.write_bytes(b"new base")
    output.write_bytes(b"previous good chart")

    def fail(*_args, **_kwargs):
        raise RuntimeError("Excel failed")

    monkeypatch.setattr(envelope_chart, "_create_combined_envelope_plot_with_excel", fail)

    with pytest.raises(RuntimeError, match="Excel failed"):
        envelope_chart.create_combined_envelope_plot(source, output, excel=object())

    assert output.read_bytes() == b"previous good chart"
    assert not list(tmp_path.glob(".*.tmp.xlsx"))


def test_combined_envelope_plot_honors_move_labels_setting(tmp_path, monkeypatch) -> None:
    from results_analysis_app import envelope_chart

    source = tmp_path / "MM_66.xlsx"
    source.write_bytes(b"base workbook")
    calls: list[object] = []

    def create(_excel, _input, staged, *_args) -> None:
        staged.write_bytes(b"chart workbook")

    monkeypatch.setattr(envelope_chart, "_create_combined_envelope_plot_with_excel", create)
    monkeypatch.setattr(envelope_chart, "_patch_workbook_native_data_labels", lambda *_args: None)
    monkeypatch.setattr(envelope_chart, "move_envelope_labels", lambda *_args, **_kwargs: calls.append(True))

    disabled = tmp_path / "disabled.xlsx"
    envelope_chart.create_combined_envelope_plot(source, disabled, excel=object(), move_labels=False)
    assert disabled.read_bytes() == b"chart workbook"
    assert calls == []

    enabled = tmp_path / "enabled.xlsx"
    envelope_chart.create_combined_envelope_plot(source, enabled, excel=object(), move_labels=True)
    assert enabled.read_bytes() == b"chart workbook"
    assert calls == [True]


def test_envelope_label_movement_starts_from_original_native_layout() -> None:
    from results_analysis_app import envelope_chart

    cfg = {
        "name": envelope_chart.LL_SERIES_NAME,
        "annotation_times": [0.004],
    }
    native = envelope_chart._build_data_labels_xml({0.004: 3}, cfg)
    movement = envelope_chart._build_data_labels_xml({0.004: 3}, cfg)
    ns = envelope_chart.OOXML_NS["c"]
    native_x = native.find(f".//{{{ns}}}manualLayout/{{{ns}}}x").attrib["val"]
    native_y = native.find(f".//{{{ns}}}manualLayout/{{{ns}}}y").attrib["val"]
    movement_x = movement.find(f".//{{{ns}}}manualLayout/{{{ns}}}x").attrib["val"]
    movement_y = movement.find(f".//{{{ns}}}manualLayout/{{{ns}}}y").attrib["val"]

    assert (native_x, native_y) == (
        envelope_chart.OOXML_DATALABEL_LAYOUTS_BY_SERIES[envelope_chart.LL_SERIES_NAME][0.004]["x"],
        envelope_chart.OOXML_DATALABEL_LAYOUTS_BY_SERIES[envelope_chart.LL_SERIES_NAME][0.004]["y"],
    )
    assert (movement_x, movement_y) == (native_x, native_y)


def test_fast_array_envelope_matches_dataframe_path() -> None:
    import numpy as np
    import pandas as pd

    from results_analysis_app.voltage_envelope import _apply_envelope, _apply_envelope_arrays

    time = np.round(np.arange(0.0, 0.1, 0.0002), 6)
    phases = [
        np.sin(2 * np.pi * 50 * time) * 100,
        np.sin(2 * np.pi * 50 * time + 2.1) * 80,
        np.zeros_like(time),
    ]
    source = pd.DataFrame(
        {
            "Time (s)": time,
            "A": phases[0],
            "B": phases[1],
            "C": phases[2],
        }
    )

    slow = _apply_envelope(source, time_step=0.002, time_end=0.05)
    fast = _apply_envelope_arrays(time, phases, time_step=0.002, time_end=0.05)
    fast_reused = _apply_envelope_arrays(
        time,
        phases,
        time_step=0.002,
        time_end=0.05,
        absolute_phase_values=[np.abs(phase) for phase in phases],
    )

    pd.testing.assert_frame_equal(fast, slow)
    pd.testing.assert_frame_equal(fast_reused, fast)


def test_envelope_processing_stops_at_available_waveform_end() -> None:
    import numpy as np
    import pandas as pd

    from results_analysis_app.voltage_envelope import _apply_envelope, _apply_envelope_arrays

    time = np.round(np.arange(0.0, 0.101, 0.001), 6)
    phases = [np.full_like(time, 10.0), np.full_like(time, 8.0)]
    source = pd.DataFrame({"Time (s)": time, "A": phases[0], "B": phases[1]})

    slow = _apply_envelope(source, time_step=0.01, time_end=0.2)
    fast = _apply_envelope_arrays(time, phases, time_step=0.01, time_end=0.2)

    pd.testing.assert_frame_equal(fast, slow)
    assert fast.index[-1] == 0.09
    assert fast.notna().all().all()
    assert (fast["Max_A"] == 10.0).all()


def test_chart_x_max_is_bounded_by_available_data() -> None:
    from results_analysis_app.envelope_chart import _bounded_x_axis

    assert _bounded_x_axis({"x_max": 1.0}, 0.5)["x_max"] == 0.5
    assert _bounded_x_axis({"x_max": 0.2}, 0.5)["x_max"] == 0.2
    assert _bounded_x_axis({"x_max": None}, 0.5)["x_max"] == 0.5
    assert _bounded_x_axis({"x_max": None, "x_major": None}, 0.5)["x_major"] == 0.05


def test_automatic_time_major_uses_readable_ten_interval_step() -> None:
    from results_analysis_app.project_config import automatic_time_major

    assert automatic_time_major(0.5) == 0.05
    assert automatic_time_major(0.3) == 0.025
    assert automatic_time_major(2.0) == 0.2
    assert automatic_time_major(None) is None


def test_envelope_inf_inventory_is_filtered_before_scope_selection(tmp_path) -> None:
    from results_analysis_app.exclusions import ExclusionMatcher, ExclusionRule
    from results_analysis_app.models import ScopeEntry
    from results_analysis_app.voltage_envelope import _inf_inventory, _selected_inf_paths

    case_root = tmp_path / "Case_folder"
    case_root.mkdir()
    first = case_root / "C1_r00001.inf"
    second = case_root / "C2_r00001.inf"
    first.write_text("", encoding="utf-8")
    second.write_text("", encoding="utf-8")

    inventory = _inf_inventory(
        case_root,
        ExclusionMatcher([ExclusionRule(case="C2", run=1)]),
    )

    assert inventory == [first]
    assert _selected_inf_paths(inventory, ScopeEntry.full()) == [first]


def test_envelope_workbook_is_formatted_during_write(tmp_path) -> None:
    from openpyxl import load_workbook
    import pandas as pd

    from results_analysis_app.voltage_envelope import HIGH_VOLTAGE_COLUMNS, NONCONV_COLUMNS, _write_workbook

    path = tmp_path / "MM_66.xlsx"
    data = pd.DataFrame({"Time (s)": [0.0], "Max_A": [1.0]})
    _write_workbook(
        path,
        data,
        data,
        pd.DataFrame(columns=NONCONV_COLUMNS),
        pd.DataFrame(columns=HIGH_VOLTAGE_COLUMNS),
    )

    workbook = load_workbook(path, read_only=False)
    try:
        assert workbook["LGp"].freeze_panes == "A2"
        assert workbook["LGp"].auto_filter.ref == "A1:B1"
        assert [cell.value for cell in workbook["High voltage exclusions"][1]] == HIGH_VOLTAGE_COLUMNS
    finally:
        workbook.close()


def test_autofit_workbook_uses_excel_native_autofit(tmp_path) -> None:
    from results_analysis_app.excel import autofit_workbook

    class DummyColumns:
        def __init__(self) -> None:
            self.calls = 0

        def AutoFit(self) -> None:
            self.calls += 1

    class DummyWorksheet:
        def __init__(self) -> None:
            self.columns = DummyColumns()
            self.UsedRange = type("UsedRange", (), {"Columns": self.columns})()

    class DummyWorkbook:
        def __init__(self) -> None:
            self.Worksheets = [DummyWorksheet(), DummyWorksheet()]
            self.saved = False
            self.closed = False

        def Save(self) -> None:
            self.saved = True

        def Close(self, SaveChanges: bool) -> None:
            self.closed = SaveChanges

    class DummyWorkbooks:
        def __init__(self, workbook) -> None:
            self.workbook = workbook
            self.open_args = None

        def Open(self, *args, **kwargs):
            self.open_args = (args, kwargs)
            return self.workbook

    workbook = DummyWorkbook()
    excel = type("Excel", (), {})()
    excel.Workbooks = DummyWorkbooks(workbook)
    path = tmp_path / "MM_66.xlsx"

    autofit_workbook(excel, path)

    assert excel.Workbooks.open_args[0] == (str(path.resolve()),)
    assert excel.Workbooks.open_args[1] == {"UpdateLinks": 0, "ReadOnly": False}
    assert [sheet.columns.calls for sheet in workbook.Worksheets] == [1, 1]
    assert workbook.saved is True
    assert workbook.closed is True


def test_analysis_high_voltage_violation_excludes_the_bus_from_both_envelopes(
    tmp_path,
    monkeypatch,
) -> None:
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.exclusions import ExclusionMatcher

    inf_path = tmp_path / "C1_r00001.inf"
    inf_path.write_text("", encoding="utf-8")
    descriptors = pd.DataFrame(
        {
            "PGB": [1, 2],
            "Description": ["MM_LGp_a", "MM_LLp_a"],
            "Group": ["MM_66_A", "MM_66_A"],
        }
    )
    monkeypatch.setattr(voltage_envelope, "_parse_inf", lambda *_args: descriptors)
    monkeypatch.setattr(voltage_envelope, "_read_out_files", lambda *_args: {})

    def build_bus(_df, bus, *_args):
        measurement = _args[5]
        exclusions = []
        if measurement == "LGp":
            exclusions.append(
                {
                    "Case": "C1",
                    "Run": 1,
                    "MM_name": bus,
                    "Measurement": measurement,
                    "Signal": "Va",
                    "File": "C1_01.out",
                    "Excluded_values": 1,
                    "Max_abs": 600.0,
                    "Limit": 500.0,
                    "Source": "Analysis",
                }
            )
        return object(), exclusions

    monkeypatch.setattr(voltage_envelope, "_read_bus_waveforms", build_bus)
    monkeypatch.setattr(
        voltage_envelope,
        "_apply_bus_waveforms",
        lambda *_args: pd.DataFrame({"Time (s)": [0.0], "Max_A": [1.0]}),
    )

    entries, exclusions = voltage_envelope._read_run_entries(
        inf_path,
        500.0,
        "66",
        "MM_66",
        ExclusionMatcher(),
    )

    assert entries == []
    assert len(exclusions) == 1

    entries, exclusions = voltage_envelope._read_run_entries(
        inf_path,
        500.0,
        "66",
        "MM_66",
        ExclusionMatcher(),
        high_voltage_include_overrides={
            voltage_envelope._high_voltage_key("66", "C1", 1, "MM_66_A")
        },
    )

    assert [measurement for measurement, _df in entries] == ["LGp", "LLp"]
    assert exclusions == []


def test_high_voltage_sheet_preserves_per_signal_analysis_rows() -> None:
    import pandas as pd

    from results_analysis_app.voltage_envelope import HIGH_VOLTAGE_COLUMNS, _map_exclusion_fault_types

    detected = [
        {
            "Case": "C1",
            "Run": 1,
            "MM_name": "MM_66_A",
            "Measurement": "LGp",
            "Signal": "Va",
            "File": "C1_01.out",
            "Excluded_values": 2,
            "Max_abs": 600.0,
            "Limit": 500.0,
            "Source": "Analysis",
        },
        {
            "Case": "C1",
            "Run": 1,
            "MM_name": "MM_66_A",
            "Measurement": "LLp",
            "Signal": "Vb",
            "File": "C1_02.out",
            "Excluded_values": 3,
            "Max_abs": 650.0,
            "Limit": 500.0,
        },
    ]

    result = _map_exclusion_fault_types(
        pd.DataFrame(detected),
        pd.DataFrame(),
        HIGH_VOLTAGE_COLUMNS,
    )

    assert list(result.columns) == HIGH_VOLTAGE_COLUMNS
    assert result["Case"].tolist() == ["C1", "C1"]
    assert result["Measurement"].tolist() == ["LGp", "LLp"]
    assert result["Signal"].tolist() == ["Va", "Vb"]
    assert result["Excluded_values"].tolist() == [2, 3]
    assert result["Max_abs"].tolist() == [600.0, 650.0]


def test_fault_mapping_is_case_insensitive_and_keeps_reused_runs_separate() -> None:
    import pandas as pd

    from results_analysis_app import voltage_envelope

    statistics = pd.DataFrame(
        [
            {"Case": "Case-A", "Run#": 1, "Fault_type": "AG"},
            {"Case": "Case-B", "Run#": 1, "Fault_type": "ABG"},
        ]
    )
    phase_rows = pd.DataFrame(
        {
            "Case_A": ["case-a", "CASE-B", "Case-A"],
            "Run_A": [1, 1, 1],
            "Max_A": [10.0, 20.0, 30.0],
        }
    )

    mapped = voltage_envelope._map_fault_types_phase(phase_rows, statistics)
    exclusions = voltage_envelope._map_exclusion_fault_types(
        pd.DataFrame({"Case": ["case-a", "CASE-B"], "Run": [1, 1]}),
        statistics,
        ["Case", "Run", "Fault_type"],
    )

    assert mapped["Fault_type_A"].tolist() == ["AG", "ABG", "AG"]
    assert mapped["Max_A"].tolist() == [10.0, 20.0, 30.0]
    assert exclusions["Fault_type"].tolist() == ["AG", "ABG"]
    assert len(exclusions) == 2


def test_sustained_fault_mapping_uses_case_insensitive_case_run_key() -> None:
    import pandas as pd

    from results_analysis_app import sustained_sdpf, voltage_envelope

    phase = sustained_sdpf.PhaseStressResult(
        measurement="LGp",
        phase="A-G",
        sdpf_rms_kv=0.0,
        sdpf_peak_kv=0.0,
        margin_rms_kv=0.0,
        margin_peak_kv=0.0,
        longest_margin_s=0.0,
        longest_sdpf_s=0.0,
        sustained_peak_kv=0.0,
        sustained_rms_kv=0.0,
        sustained_ratio=0.0,
        classification="",
    )
    cached_result = sustained_sdpf.SustainedSDPFResult(
        scope_folder="Full",
        voltage="66",
        case="case-a",
        run=1,
        mm_name="MM_66_A",
        fault_type="",
        duration_s=0.1,
        governing=phase,
        phases=(phase,),
    )
    statistics = pd.DataFrame(
        [{"Case": "Case-A", "Run#": 1, "Fault_type": "AG"}]
    )

    results = voltage_envelope._sustained_results_for_scope(
        [{"result": cached_result.to_dict()}],
        "Full",
        "66",
        0.1,
        statistics,
        None,
        "signature",
        1,
    )

    assert len(results) == 1
    assert results[0].fault_type == "AG"


def test_frequency_detection_tries_later_phases_before_fallback() -> None:
    import numpy as np

    from results_analysis_app.voltage_envelope import _detect_frequency_from_arrays

    time = np.round(np.arange(0.0, 0.1, 0.0002), 6)
    no_crossings = np.ones_like(time)
    valid_60hz = np.sin(2 * np.pi * 60 * time)
    fallback_events: list[str] = []

    detected = _detect_frequency_from_arrays(
        time,
        [no_crossings, valid_60hz],
        50.0,
        "case run bus",
        fallback_events.append,
    )

    assert detected == 60.0
    assert fallback_events == []

    detected = _detect_frequency_from_arrays(
        time,
        [no_crossings],
        50.0,
        "case run bus",
        fallback_events.append,
    )

    assert detected == 50.0
    assert fallback_events == ["case run bus"]


def test_voltage_run_reads_cancel_queued_reads(tmp_path, monkeypatch) -> None:
    import pytest

    from results_analysis_app import voltage_envelope
    from results_analysis_app.exclusions import ExclusionMatcher

    paths = [tmp_path / f"C1_r{i:05d}.inf" for i in range(20)]
    state = {"cancelled": False, "calls": 0}

    def check_cancel() -> None:
        if state["cancelled"]:
            raise RuntimeError("Operation stopped by user.")

    def fake_read_run_entries(*args, **_kwargs):
        state["calls"] += 1
        state["cancelled"] = True
        next(arg for arg in reversed(args) if callable(arg))()
        return [], []

    monkeypatch.setattr(voltage_envelope, "_read_run_entries", fake_read_run_entries)

    with pytest.raises(RuntimeError, match="Operation stopped by user"):
        voltage_envelope._read_voltage_runs(
            paths,
            "66",
            "MM_66",
            72.5,
            ExclusionMatcher(),
            1,
            None,
            check_cancel,
        )

    assert state["calls"] == 1


def test_voltage_run_process_worker_returns_envelope_data(tmp_path) -> None:
    from concurrent.futures import ProcessPoolExecutor

    import numpy as np

    from results_analysis_app import voltage_envelope
    from results_analysis_app.exclusions import ExclusionMatcher
    from pscad_plotter_app_v3.services.waveform_io import parse_inf_descriptors

    inf_path = tmp_path / "C1_r00001.inf"
    inf_path.write_text(
        '\n'.join(
            [
                'PGB(1) Output Desc="MM_LGp_a" Group="MM_66_A" Units="kV"',
                'PGB(2) Output Desc="MM_LLp_a" Group="MM_66_A" Units="kV"',
            ]
        ),
        encoding="utf-8",
    )
    time_values = np.arange(0.0, 0.1, 0.0002)
    out_rows = [
        " ".join(f"{value:.12g}" for value in (time, np.sin(2 * np.pi * 50 * time), np.cos(2 * np.pi * 50 * time)))
        for time in time_values
    ]
    out_path = inf_path.with_name("C1_r00001_01.out")
    out_path.write_text("header\n" + "\n".join(out_rows), encoding="utf-8")
    descriptors = parse_inf_descriptors(inf_path)

    with ProcessPoolExecutor(max_workers=1) as executor:
        cache = voltage_envelope._read_voltage_runs(
            [inf_path],
            "66",
            "MM_66",
            72.5,
            ExclusionMatcher(),
            1,
            None,
            None,
            time_end=0.1,
            inf_descriptor_cache={inf_path: descriptors},
            executor=executor,
            process_pool=True,
        )

    entries, exclusions = cache[inf_path]
    assert [measurement for measurement, _df in entries] == ["LGp", "LLp"]
    assert exclusions == []


def test_envelope_manifest_validates_artifacts_and_return_outputs(tmp_path) -> None:
    from results_analysis_app import voltage_envelope

    project_root = tmp_path / "Project"
    output_dir = project_root / "Voltage_envelope" / "Full"
    output_dir.mkdir(parents=True)
    returned = output_dir / "MM_66_with_combined_plot.xlsx"
    auxiliary = output_dir / "MM_66.xlsx"
    returned.write_bytes(b"chart")
    auxiliary.write_bytes(b"base")

    voltage_envelope._write_envelope_manifest(
        project_root,
        "signature",
        [returned, auxiliary],
        return_outputs=[returned],
    )

    assert voltage_envelope._envelope_manifest_matches(project_root, "signature") == [returned]
    auxiliary.unlink()
    assert voltage_envelope._envelope_manifest_matches(project_root, "signature") is None


def test_envelope_source_inventory_matches_per_file_manifest(tmp_path) -> None:
    from results_analysis_app import voltage_envelope

    project_root = tmp_path / "Project"
    source_dir = project_root / "Case_folder" / "C1.1"
    source_dir.mkdir(parents=True)
    inf_path = source_dir / "C1_r00001.inf"
    inf_path.write_text("descriptor", encoding="utf-8")
    matching_out = source_dir / "C1_r00001_01.out"
    matching_out.write_text("waveform", encoding="utf-8")
    (source_dir / "C1_r00002_01.out").write_text("other", encoding="utf-8")

    inventory = voltage_envelope._source_file_inventory(project_root, [inf_path])

    assert voltage_envelope._run_source_manifest(project_root, inf_path) == (
        voltage_envelope._run_source_manifest(project_root, inf_path, inventory)
    )


def test_envelope_source_inventory_indexes_case_prefix_outputs(tmp_path) -> None:
    from results_analysis_app import voltage_envelope

    project_root = tmp_path / "Project"
    source_dir = project_root / "Case_folder" / "C1.1"
    source_dir.mkdir(parents=True)
    inf_path = source_dir / "C1_r00001.inf"
    inf_path.write_text("descriptor", encoding="utf-8")
    expected = {
        "C1_r00001.out",
        "C1_r00001_01.out",
        "C1_r000010_extra.out",
    }
    for name in expected | {"C1_r00002_01.out"}:
        (source_dir / name).write_text("waveform", encoding="utf-8")

    inventory = voltage_envelope._source_file_inventory(project_root, [inf_path])

    assert {
        path.name for path in inventory.output_paths(source_dir, inf_path.stem)
    } == expected


def test_sustained_cache_signature_tracks_summary_workbook_version() -> None:
    from results_analysis_app import sustained_sdpf, voltage_envelope

    settings = sustained_sdpf.SustainedSDPFSettings(enabled=True)
    versions = voltage_envelope._sustained_cache_versions(settings)

    assert versions == {
        "sustained_sdpf_result_version": sustained_sdpf.RESULT_VERSION,
        "sustained_sdpf_summary_version": sustained_sdpf.SUMMARY_WORKBOOK_VERSION,
    }
    original_signature = voltage_envelope._cache_signature({"settings": versions})
    versions["sustained_sdpf_summary_version"] += 1
    assert voltage_envelope._cache_signature({"settings": versions}) != original_signature
    assert voltage_envelope._sustained_cache_versions(
        sustained_sdpf.SustainedSDPFSettings(enabled=False)
    ) == {}


def test_nonconvergent_scan_process_workers_preserve_results(tmp_path) -> None:
    import pandas as pd

    from results_analysis_app import voltage_envelope

    case_root = tmp_path / "Case_folder" / "C1.1"
    case_root.mkdir(parents=True)
    (case_root / "CB_01_0001.out").write_text(
        "metadata\nRun# CB_IIp CB_IIr\n1 600 300\n2 10 20\n",
        encoding="utf-8",
    )

    result = voltage_envelope._find_non_convergent_cases(
        tmp_path / "Case_folder",
        pd.DataFrame(columns=["Case", "Run#", "Fault_type"]),
        500.0,
        250.0,
        worker_count=2,
    )

    assert result[["Case", "Run", "Signal", "Value"]].to_dict("records") == [
        {"Case": "C1", "Run": 1, "Signal": "CB_IIp", "Value": "600"},
        {"Case": "C1", "Run": 1, "Signal": "CB_IIr", "Value": "300"},
    ]


def test_automatic_envelope_workers_use_eighty_percent_with_safe_cap(monkeypatch) -> None:
    from results_analysis_app import voltage_envelope

    monkeypatch.setattr(voltage_envelope.os, "process_cpu_count", lambda: 32, raising=False)
    assert voltage_envelope._configured_worker_count(0) == 26

    monkeypatch.setattr(voltage_envelope.os, "process_cpu_count", lambda: 128, raising=False)
    assert voltage_envelope._configured_worker_count(0) == 60

    monkeypatch.setattr(voltage_envelope.os, "process_cpu_count", lambda: None, raising=False)
    monkeypatch.setattr(voltage_envelope.os, "cpu_count", lambda: 8)
    assert voltage_envelope._configured_worker_count(0) == 7

    monkeypatch.setattr(voltage_envelope.os, "cpu_count", lambda: 6)
    assert voltage_envelope._configured_worker_count(0) == 5

    monkeypatch.setattr(voltage_envelope.os, "process_cpu_count", lambda: 1, raising=False)
    assert voltage_envelope._configured_worker_count(0) == 1
    assert voltage_envelope._configured_worker_count(4) == 4
    assert voltage_envelope._configured_worker_count(100) == 60


def test_envelope_build_reuses_shared_run_executor(tmp_path, monkeypatch) -> None:
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry
    from results_analysis_app.project_config import ProjectTiming

    project = tmp_path / "Project"
    (project / "Case_folder").mkdir(parents=True)
    inf_path = project / "Case_folder" / "C1_r00001.inf"
    inf_path.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        voltage_envelope,
        "_read_stat_files",
        lambda _root, **_kwargs: pd.DataFrame(),
    )
    monkeypatch.setattr(voltage_envelope, "_find_non_convergent_cases", lambda *_args, **_kwargs: pd.DataFrame())
    monkeypatch.setattr(voltage_envelope, "_selected_inf_paths", lambda *_args: [inf_path])
    monkeypatch.setattr(voltage_envelope, "_read_inf_descriptor_cache", lambda *_args: {})
    monkeypatch.setattr(
        voltage_envelope,
        "load_project_timing",
        lambda _root: ProjectTiming(final_duration=2.5),
    )
    monkeypatch.setattr(voltage_envelope, "load_voltage_configs", lambda *_args, **_kwargs: {})

    calls = []

    def fake_build(*args, **kwargs):
        calls.append((args[5], args[12], args[16], args[22]))
        return voltage_envelope._VoltageBuildResult([], [], [])

    monkeypatch.setattr(voltage_envelope, "_build_voltage_workbooks", fake_build)

    logs = []
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66", "161"],
        envelope_workers=4,
        build_charts=False,
        log=logs.append,
    )

    assert any(
        "logical CPUs=" in message and "shared run-read pool=4" in message
        for message in logs
    )
    assert sorted(call[0] for call in calls) == ["161", "66"]
    assert [call[1] for call in calls] == [2.5, 2.5]
    assert [call[2] for call in calls] == [4, 4]
    assert len({id(call[3]) for call in calls}) == 1

    calls.clear()
    voltage_envelope.build_voltage_envelopes(
        project,
        [ScopeEntry.full()],
        ["66"],
        envelope_workers=4,
        envelope_time_end=0.75,
        build_charts=False,
    )

    assert [call[1] for call in calls] == [0.75]


def test_envelope_merge_ignores_shorter_runs_after_their_end() -> None:
    import pandas as pd

    from results_analysis_app.voltage_envelope import _reduce_merge

    short = pd.DataFrame(
        {
            "Max_A": [10.0, 9.0],
            "MM_name": ["MM_short"] * 2,
            "Case": ["C1-1"] * 2,
        }
    )
    long = pd.DataFrame(
        {
            "Max_A": [8.0, 7.0, 6.0],
            "MM_name": ["MM_long"] * 3,
            "Case": ["C2-1"] * 3,
        }
    )

    result = _reduce_merge([short, long], time_step=0.5)

    assert result["Max_A"].tolist() == [10.0, 9.0, 6.0]
    assert not (result["Max_A"] == 0.0).any()


def test_envelope_reduction_preserves_ranked_source_provenance() -> None:
    import numpy as np
    import pandas as pd

    from results_analysis_app.voltage_envelope import _reduce_merge

    first = pd.DataFrame(
        {
            "Max_A": [10.0, 1.0, np.nan],
            "Max_B": [9.0, 5.0, np.nan],
            "MM_name": ["MM_1"] * 3,
            "Case": ["C1-1"] * 3,
        }
    )
    second = pd.DataFrame(
        {
            "Max_A": [9.0, 8.0, 7.0],
            "Max_B": [9.0, 7.0, np.nan],
            "MM_name": ["MM_2"] * 3,
            "Case": ["C2-2"] * 3,
        }
    )

    result = _reduce_merge([first, second], time_step=0.01)

    assert result["Max_A"].tolist() == [10.0, 8.0, 7.0]
    assert result["Case_A"].tolist() == ["C1", "C2", "C2"]
    assert result["Run_A"].tolist() == [1, 2, 2]
    assert result.loc[0, "Case_B"] == "C1"
    assert result.loc[1, "Case_B"] == "C2"
    assert np.isnan(result.loc[2, "Max_B"])


def test_envelope_dashboard_export_preserves_hyphens_in_case_names(tmp_path) -> None:
    import pandas as pd

    from results_analysis_app import voltage_envelope
    from results_analysis_app.models import ScopeEntry

    source = pd.DataFrame(
        {
            "Max_A": [12.3],
            "MM_name": ["MM_66_A"],
            "Case": ["Grid-Case-7"],
        }
    )
    statistics = pd.DataFrame(
        [{"Case": "Grid-Case", "Run#": 7, "Fault_type": "AG"}]
    )
    fragments_dir = tmp_path / "fragments"
    fragments_dir.mkdir()
    fragments = voltage_envelope._write_dashboard_csv_fragments(
        fragments_dir,
        "66",
        "Full",
        [("LGp", source)],
        statistics,
        0.1,
        None,
    )
    project = tmp_path / "project"
    outputs = voltage_envelope._write_dashboard_csv_outputs(
        project,
        [ScopeEntry.full()],
        fragments,
        None,
        None,
    )

    dashboard_csv = project / "Dashboards" / "Envelope" / "Full" / "LGp.csv"
    assert dashboard_csv in outputs
    result = pd.read_csv(dashboard_csv)

    assert result.loc[0, "Case"] == "Grid-Case"
    assert result.loc[0, "Run"] == 7
    assert result.loc[0, "Fault_type"] == "AG"
    assert result.loc[0, "Max_all"] == 12.3
