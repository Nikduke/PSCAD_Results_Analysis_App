from __future__ import annotations


def _write_inf(path, group: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'PGB(1) Output Desc="MM_LGp_a" Group="{group}" Units="kV"\n',
        encoding="utf-8",
    )


def test_pni_run_index_groups_subsystems_under_logical_case_and_scope(tmp_path) -> None:
    from pscad_plotter_app_v3.models import ProjectMode
    from pscad_plotter_app_v3.services.project import (
        ProjectDiscoveryService,
        RunAvailabilityService,
    )
    from results_analysis_app.models import ScopeEntry
    from results_analysis_app import scanner
    from results_analysis_app.voltage_envelope import _selected_inf_paths

    project = tmp_path / "PniStudy"
    case_root = project / "Case_folder"
    expected: dict[str, dict[int, tuple]] = {}
    subsystems_by_case = {
        "C1_F01": (("HKW", "MM_66_A"), ("STR_A", "MM_230_B")),
        "C2_F02": (
            ("HKW", "MM_66_A"),
            ("STR_A", "MM_230_B"),
            ("STR_B", "MM_161_C"),
        ),
    }
    for case, subsystems in subsystems_by_case.items():
        for subsystem, group in subsystems:
            output_dir = case_root / case / f"{subsystem}.if15_x86"
            for run in (1, 2):
                path = output_dir / f"{subsystem}_r{run:05}.inf"
                _write_inf(path, group)
                expected.setdefault(case, {}).setdefault(run, tuple())
                expected[case][run] = (*expected[case][run], path)

    context = ProjectDiscoveryService().discover(project, pni_case_mode=True)
    assert context.project_mode is ProjectMode.STUDY
    index = RunAvailabilityService().build_index(context)
    scan = scanner.scan_project(project, pni_case_mode=True)

    assert index == expected
    assert list(index) == ["C1_F01", "C2_F02"]
    assert all(len(paths) == 2 for paths in index["C1_F01"].values())
    assert all(len(paths) == 3 for paths in index["C2_F02"].values())
    assert [case.name for case in scan.case_infos] == ["C1_F01", "C2_F02"]
    assert scanner.project_scan_manifest(project)["pni_case_mode"] is False
    assert scanner.project_scan_manifest(
        project,
        pni_case_mode=True,
    )["pni_case_mode"] is True

    selected = _selected_inf_paths(
        [path for runs in index.values() for paths in runs.values() for path in paths],
        ScopeEntry(name="Include_C2_F02", mode="include", tokens=["C2_F02"]),
        pni_case_mode=True,
    )
    assert {path.parents[1].name for path in selected} == {"C2_F02"}
    assert len(selected) == 6


def test_pni_run_index_discovers_member_count_independently_per_project(tmp_path) -> None:
    from pscad_plotter_app_v3.services.project import (
        ProjectDiscoveryService,
        RunAvailabilityService,
    )

    discovered_counts = {}
    for project_name, member_count in (("PniSmall", 2), ("PniLarge", 14)):
        project = tmp_path / project_name
        for member_index in range(member_count):
            member = f"Subsystem_{member_index:02d}"
            inf_path = (
                project
                / "Case_folder"
                / "C1_F01"
                / f"{member}.if15_x86"
                / f"{member}_r00001.inf"
            )
            _write_inf(inf_path, f"MM_{member_index:02d}")

        context = ProjectDiscoveryService().discover(
            project,
            pni_case_mode=True,
        )
        index = RunAvailabilityService().build_index(context)
        discovered_counts[project_name] = len(index["C1_F01"][1])

    assert discovered_counts == {"PniSmall": 2, "PniLarge": 14}


def test_pni_envelope_rows_keep_logical_case_and_member_bus(tmp_path, monkeypatch) -> None:
    import numpy as np
    import pandas as pd

    from pscad_plotter_app_v3.services.waveform_io import out_file_for_pgb
    from results_analysis_app import voltage_envelope
    from results_analysis_app.exclusions import ExclusionMatcher

    members = (
        ("HKW", "MM_66_A", 11.0),
        ("STR_A", "MM_66_B", 22.0),
    )
    inf_paths = []
    values_by_path = {}
    for subsystem, group, value in members:
        inf_path = (
            tmp_path
            / "Case_folder"
            / "C1_F01"
            / f"{subsystem}.if15_x86"
            / f"{subsystem}_r00001.inf"
        )
        _write_inf(inf_path, group)
        inf_paths.append(inf_path)
        values_by_path[inf_path] = value

    def fake_read_out_files(df_desc, inf_path, _check_cancel=None):
        out_path, column = out_file_for_pgb(inf_path, int(df_desc.iloc[0]["PGB"]))
        values = np.full(4, values_by_path[inf_path], dtype=float)
        return {out_path: (np.arange(4, dtype=float), {column: values})}

    monkeypatch.setattr(voltage_envelope, "_read_out_files", fake_read_out_files)
    monkeypatch.setattr(
        voltage_envelope,
        "_apply_bus_waveforms",
        lambda waveforms, *_args, **_kwargs: pd.DataFrame(
            {"Max_A": [float(waveforms.values[0][0])]}
        ),
    )

    for inf_path, (_subsystem, group, expected_value) in zip(inf_paths, members):
        entries, exclusions = voltage_envelope._read_run_entries(
            inf_path,
            limit=1_000.0,
            voltage_key="66",
            bus_prefix="MM_66",
            exclusion_matcher=ExclusionMatcher(),
            pni_case_mode=True,
        )

        assert exclusions == []
        assert len(entries) == 1
        measurement, frame = entries[0]
        assert measurement == "LGp"
        assert frame[["Case", "MM_name", "Max_A"]].iloc[0].to_dict() == {
            "Case": "C1_F01-1",
            "MM_name": group,
            "Max_A": expected_value,
        }


def test_pni_mm_group_routes_to_the_owning_subsystem_inf(tmp_path) -> None:
    import pytest

    from pscad_plotter_app_v3.services.project_conventions import (
        resolve_inf_path_for_group,
    )
    from pscad_plotter_app_v3.services.renderer import MatplotlibRenderer

    hkw_inf = tmp_path / "C1_F01" / "HKW.if15_x86" / "HKW_r00001.inf"
    str_inf = tmp_path / "C1_F01" / "STR_A.if15_x86" / "STR_A_r00001.inf"
    _write_inf(hkw_inf, "MM_66_A")
    _write_inf(str_inf, "MM_230_B")
    sources = (hkw_inf, str_inf)

    assert resolve_inf_path_for_group(sources, "MM_230_B") == str_inf
    renderer = MatplotlibRenderer({"C1_F01": {1: sources}}, pni_case_mode=True)
    assert renderer.resolve_inf_path("C1_F01", 1, "MM_66_A") == hkw_inf
    with pytest.raises(FileNotFoundError, match="MM_400_missing"):
        resolve_inf_path_for_group(sources, "MM_400_missing")

    duplicate_inf = tmp_path / "C1_F01" / "STR_B.if15_x86" / "STR_B_r00001.inf"
    _write_inf(duplicate_inf, "MM_66_A")
    with pytest.raises(ValueError, match="appears in multiple"):
        resolve_inf_path_for_group((*sources, duplicate_inf), "MM_66_A")


def test_pni_renderer_uses_case_statistics_for_group_owner_and_fault_label(
    tmp_path,
    monkeypatch,
) -> None:
    from pscad_plotter_app_v3.models import PlotJob, PlotMode
    from pscad_plotter_app_v3.services.project import (
        ProjectDiscoveryService,
        RunAvailabilityService,
    )
    from pscad_plotter_app_v3.services.renderer import MatplotlibRenderer

    project = tmp_path / "PniStudy"
    (project / "Results").mkdir(parents=True)

    c1_hkw = project / "Case_folder" / "C1_F01" / "HKW.if15_x86"
    c1_str_a = project / "Case_folder" / "C1_F01" / "STR_A.if15_x86"
    c1_str_b = project / "Case_folder" / "C1_F01" / "STR_B.if15_x86"
    c1_str_c = project / "Case_folder" / "C1_F01" / "STR_C.if15_x86"
    c2_hkw = project / "Case_folder" / "C2_F02" / "HKW.if15_x86"
    c2_str_a = project / "Case_folder" / "C2_F02" / "STR_A.if15_x86"

    _write_inf(c1_hkw / "HKW_r00001.inf", "MM_38_A")
    c1_owner_inf = c1_str_a / "STR_A_r00001.inf"
    _write_inf(c1_owner_inf, "MM_66_WTT31")
    _write_inf(c1_str_a / "STR_A_r00002.inf", "MM_66_WTT31")
    _write_inf(c1_str_a / "STR_A_r00003.inf", "MM_66_WTT31")
    _write_inf(c1_str_b / "STR_B_r00001.inf", "MM_230_B")
    _write_inf(c1_str_c / "STR_C_r00001.inf", "MM_400_C")

    _write_inf(c2_hkw / "HKW_r00001.inf", "MM_38_A")
    c2_owner_inf = c2_str_a / "STR_A_r00001.inf"
    _write_inf(c2_owner_inf, "MM_66_WTT31")

    (c1_hkw / "Statistic_01_01.out").write_text(
        "Run# Tswitch Fault_type Fault_time\n"
        "1 4.2 nan 4.1\n"
        "2 5.2 nan 5.1\n",
        encoding="utf-8",
    )
    (c1_str_b / "Statistic_01_01.out").write_text(
        "Run# Tswitch Fault_type Fault_time\n"
        "1 9.9 1.000000000 9.8\n",
        encoding="utf-8",
    )
    (c1_str_c / "Statistic_01_01.out").write_text(
        "Run# Tswitch Fault_type Fault_time\n"
        "1 10.9 4 10.8\n",
        encoding="utf-8",
    )
    (c2_hkw / "Statistic_01_01.out").write_text(
        "Run# Tswitch Fault_type Fault_time\n"
        "1 7.2 7.000000000 7.1\n",
        encoding="utf-8",
    )

    context = ProjectDiscoveryService().discover(project, pni_case_mode=True)
    run_index = RunAvailabilityService().build_index(context)
    renderer = MatplotlibRenderer(run_index, pni_case_mode=True)
    captured = {}

    def capture_single(job, inf_path, _descriptors, event_info, output_dir, *, finder):
        basename, title = renderer._make_labels(
            job.case_name,
            job.group_label,
            job.run_number,
            finder,
            event_info,
        )
        captured[(job.case_name, job.run_number)] = {
            "inf_path": inf_path,
            "event_info": event_info,
            "basename": basename,
            "title": title,
        }
        return output_dir / f"{basename}.png"

    monkeypatch.setattr(renderer, "_render_single", capture_single)

    for case_name, run_number in (
        ("C1_F01", 1),
        ("C1_F01", 2),
        ("C1_F01", 3),
        ("C2_F02", 1),
    ):
        renderer.render(
            PlotJob(
                mode=PlotMode.MM,
                case_name=case_name,
                run_number=run_number,
                group_label="MM_66_WTT31",
                output_dir=str(tmp_path / "plots"),
                trace_type="LGp",
                show_limits=False,
            )
        )

    c1_fault = captured[("C1_F01", 1)]
    assert c1_fault["inf_path"] == c1_owner_inf
    assert c1_fault["event_info"]["fault_raw"] == "1"
    assert c1_fault["event_info"]["fault_label"] == "AG"
    assert c1_fault["event_info"]["event_time_s"] == 4.2
    assert "Fault: AG" in c1_fault["title"]
    assert "_AG_001_" in c1_fault["basename"]

    c1_missing_fault = captured[("C1_F01", 2)]
    assert c1_missing_fault["event_info"]["fault_label"] == "No fault"
    assert "Fault:" not in c1_missing_fault["title"]
    assert "_nan_" not in c1_missing_fault["basename"]

    c1_missing_row = captured[("C1_F01", 3)]
    assert c1_missing_row["event_info"] is None
    assert "Fault:" not in c1_missing_row["title"]
    assert "_AG_" not in c1_missing_row["basename"]

    c2_fault = captured[("C2_F02", 1)]
    assert c2_fault["inf_path"] == c2_owner_inf
    assert c2_fault["event_info"]["fault_label"] == "ABCG"
    assert "Fault: ABCG" in c2_fault["title"]


def test_pni_off_does_not_use_sibling_statistic_files(tmp_path, monkeypatch) -> None:
    from pscad_plotter_app_v3.models import PlotJob, PlotMode
    from pscad_plotter_app_v3.services.renderer import MatplotlibRenderer

    owner_inf = tmp_path / "Case_folder" / "STR_A.if15_x86" / "STR_A_r00001.inf"
    sibling_stat = (
        tmp_path
        / "Case_folder"
        / "HKW.if15_x86"
        / "Statistic_01_01.out"
    )
    _write_inf(owner_inf, "MM_66_WTT31")
    sibling_stat.parent.mkdir(parents=True, exist_ok=True)
    sibling_stat.write_text(
        "Run# Tswitch Fault_type Fault_time\n1 4.2 7 4.1\n",
        encoding="utf-8",
    )

    renderer = MatplotlibRenderer({"STR_A": {1: owner_inf}}, pni_case_mode=False)
    captured = {}

    def capture_single(job, inf_path, _descriptors, event_info, output_dir, *, finder):
        basename, title = renderer._make_labels(
            job.case_name,
            job.group_label,
            job.run_number,
            finder,
            event_info,
        )
        captured.update(event_info=event_info, basename=basename, title=title)
        return output_dir / f"{basename}.png"

    monkeypatch.setattr(renderer, "_render_single", capture_single)
    renderer.render(
        PlotJob(
            mode=PlotMode.MM,
            case_name="STR_A",
            run_number=1,
            group_label="MM_66_WTT31",
            output_dir=str(tmp_path / "plots"),
            trace_type="LGp",
            show_limits=False,
        )
    )

    assert captured["event_info"] is None
    assert "Fault:" not in captured["title"]
    assert "ABCG" not in captured["basename"]


def test_pni_statistic_tables_keep_logical_case_and_dedupe_member_rows(tmp_path) -> None:
    from results_analysis_app import voltage_envelope

    project = tmp_path / "PniStudy"
    for subsystem in ("HKW", "STR_A"):
        statistic = (
            project
            / "Case_folder"
            / "C1_F01"
            / f"{subsystem}.if15_x86"
            / "Statistic_01_01.out"
        )
        statistic.parent.mkdir(parents=True, exist_ok=True)
        run_one_fault = "nan" if subsystem == "HKW" else "1"
        statistic.write_text(
            "Run# Tswitch Fault_type Fault_time\n"
            f"1 10.2 {run_one_fault} 10.1\n"
            "2 10.4 4 10.3\n",
            encoding="utf-8",
        )
    second_case_statistic = (
        project
        / "Case_folder"
        / "C2_F02"
        / "HKW.if15_x86"
        / "Statistic_01_01.out"
    )
    second_case_statistic.parent.mkdir(parents=True, exist_ok=True)
    second_case_statistic.write_text(
        "Run# Tswitch Fault_type Fault_time\n"
        "1 10.2 7.000000000 10.1\n",
        encoding="utf-8",
    )
    for case in ("C1_F01", "C2_F02"):
        cb_file = project / "Case_folder" / case / "HKW.if15_x86" / "CB_01_0001.out"
        cb_file.write_text(
            "metadata\nRun# CB_IIp CB_IIr\n1 600 100\n",
            encoding="utf-8",
        )

    parsed = voltage_envelope._read_stat_file(
        project / "Case_folder" / "C1_F01" / "HKW.if15_x86" / "Statistic_01_01.out",
        pni_case_mode=True,
    )
    assert parsed["Case"].unique().tolist() == ["C1_F01"]
    assert voltage_envelope.read_project_fault_types(
        project,
        pni_case_mode=True,
    ) == {
        ("c1_f01", 1): "AG",
        ("c1_f01", 2): "ABG",
        ("c2_f02", 1): "ABCG",
    }

    merged = voltage_envelope._read_stat_files(project, pni_case_mode=True)
    assert len(merged) == 3
    assert list(
        merged[["Case", "Run#", "Fault_type"]].itertuples(index=False, name=None)
    ) == [
        ("C1_F01", 1, "AG"),
        ("C1_F01", 2, "ABG"),
        ("C2_F02", 1, "ABCG"),
    ]

    nonconvergent, warnings = voltage_envelope.find_non_convergent_cases_for_project(
        project,
        cb_iip_limit=500.0,
        cb_iir_limit=250.0,
        fault_types_by_case_run=voltage_envelope.read_project_fault_types(
            project,
            pni_case_mode=True,
        ),
        pni_case_mode=True,
    )
    assert warnings == []
    assert [
        (row["Case"], row["Run"], row["Fault_type"])
        for row in nonconvergent
    ] == [("C1_F01", 1, "AG"), ("C2_F02", 1, "ABCG")]


def test_pni_mode_switch_invalidates_cached_case_layout(tmp_path, monkeypatch) -> None:
    from results_analysis_app import project_scan_runner

    project = tmp_path / "PniStudy"
    _write_inf(
        project / "Case_folder" / "C1_F01" / "HKW.if15_x86" / "HKW_r00001.inf",
        "MM_66_A",
    )
    project_path = str(project.resolve())
    cache_path = tmp_path / "scan-cache.json"
    original_scan = project_scan_runner.scanner.scan_project
    scan_calls = []

    def counted_scan(*args, **kwargs):
        scan_calls.append(kwargs.get("pni_case_mode", False))
        return original_scan(*args, **kwargs)

    monkeypatch.setattr(project_scan_runner.scanner, "scan_project", counted_scan)
    standard = project_scan_runner.scan_projects_cached(
        [project_path], project_path, 400.0, 200.0, cache_path=cache_path
    ).scans[project_path]
    pni = project_scan_runner.scan_projects_cached(
        [project_path],
        project_path,
        400.0,
        200.0,
        pni_case_mode_by_project={project_path: True},
        cache_path=cache_path,
    ).scans[project_path]
    cached = project_scan_runner.scan_projects_cached(
        [project_path],
        project_path,
        400.0,
        200.0,
        pni_case_mode_by_project={project_path: True},
        cache_path=cache_path,
    ).scans[project_path]

    assert [case.name for case in standard.case_infos] == ["HKW"]
    assert [case.name for case in pni.case_infos] == ["C1_F01"]
    assert [case.name for case in cached.case_infos] == ["C1_F01"]
    assert scan_calls == [False, True]


def test_pni_mode_is_project_specific_and_defaults_off(tmp_path) -> None:
    from results_analysis_app.models import AppSession

    project = str(tmp_path.resolve())
    session = AppSession.default()
    session.add_project(project)

    assert session.pni_case_mode_enabled_by_project.get(project, False) is False
    session.pni_case_mode_enabled_by_project[project] = True
    restored = AppSession.from_dict(session.to_dict())

    assert restored.pni_case_mode_enabled_by_project == {project: True}
