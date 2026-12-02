# PNI result layout and fault labels — plotting-app handoff

**Prepared:** 2026-10-23  
**Purpose:** Give a new Codex chat enough verified context to assess how the plotting app should identify PNI runs, route a measurement group to the correct subsystem output, and display the correct fault name. This is an evidence note, not an instruction to change code before validating the open questions below.

## The core model

In a normal PSCAD study, one logical case/run is normally represented by one project output. In the PNI example, one electrical simulation is split across multiple PSCAD case projects. Each member project writes its own waveform output, but the member outputs belong to the same logical case and run.

For plotting, use these identities:

- **Logical case:** the directory immediately under `Case_folder`, here `C1_F01`.
- **Run:** the integer suffix in each member output stem, here `r00001` through `r00050`.
- **Measurement owner:** the member project whose run `.inf` contains the requested MM `Group` descriptor.
- **Fault/event metadata:** a statistic row keyed by run number within the logical case. In this example that metadata is stored in the HKW member directory, not repeated in each member directory.

Do not treat `HKW`, `STR_A`, etc. as separate logical cases, and do not assume all waveform data for an MM element can be read from the first or “main” project. The requested group determines which member’s `.inf` and waveform files supply the plotted signal. The fault label is run metadata and can come from a different member directory.

## Verified example layout

Example root:

`C:\Users\AndreyNikishin\MY_Code\PSCAD_Results_Analysis_App\Original_examples\07_PNI_example_case`

The workspace is `HKW_WS.pswx`. The root contains 13 PSCAD case-project files: `HKW.pscx` and `STR_A.pscx` through `STR_L.pscx` (12 STR projects).

The supplied `Case_folder` contains one logical case, `C1_F01`. Its relevant layout is:

```text
Case_folder/
└── C1_F01/
    ├── HKW.if15_x86/
    │   ├── HKW_r00001.inf ... HKW_r00050.inf
    │   ├── HKW_r00001_01.out ... (numbered waveform files per run)
    │   └── Statistic_01_01.out
    ├── STR_A.if15_x86/
    │   ├── STR_A_r00001.inf ... STR_A_r00050.inf
    │   └── STR_A_r00001_01.out ...
    ├── STR_B.if15_x86/ ... STR_L.if15_x86/   (same run range)
    ├── Plots/
    └── Vestas/                                  (support files, not a member output)
```

Inspection found 13 member compiler-output directories. Each has exactly 50 run `.inf` files, with no missing run numbers from 1 to 50. The `.out` files are run- and project-specific waveform files; the `.inf` maps `PGB` output numbers to numbered `.out` files/columns and gives each signal its `Desc` and `Group`. They are not a single project-wide merged waveform stream.

Concrete ownership evidence from run 1:

- `Case_folder/C1_F01/HKW.if15_x86/HKW_r00001.inf` contains `Group="MM_38_BVW1"` descriptors.
- `Case_folder/C1_F01/STR_A.if15_x86/STR_A_r00001.inf` contains `Group="MM_66_WTT31"` descriptors.
- The STR_A descriptors include `MM_LGp_a`, `MM_LLp_a` and other phase signals for that group. A plot for `MM_66_WTT31` must therefore read STR_A’s `STR_A_r00001.inf` and its associated waveform files, not HKW’s files.

The names/counts above describe this sample only. The number and names of member projects can vary by PNI study; the implementation must discover them rather than hard-code 13 or the HKW/STR naming pattern.

## Where the fault name comes from

The only `Statistic*.out` found anywhere under this sample’s `Case_folder/C1_F01` is:

`Case_folder/C1_F01/HKW.if15_x86/Statistic_01_01.out`

Its header is:

```text
Run#  Tswitch  Fault_type  Fault_time
```

Its first data row is run `1`, switch time `4.200000000`, fault code `1.000000000`, and fault time `4.100000000`. There is no statistic file in the sampled STR_A output directory. The metadata must therefore be associated with the logical case/run, not looked up only beside the `.inf` that owns the plotted signal.

Cross-check: `Results/MM results.csv` has a row for `C1_F01`, project `STR_A`, bus/group `MM_66_WTT31`, run 1, with `Fault_type=AG` and `Fault_time=4.1`. This agrees with code `1` in the case statistic file. Treat this CSV as a cross-check/result artifact, not as proof that every plotting workflow should source metadata from it; the plotting engine currently parses the statistic output.

The repository’s current plotter convention in `project_conventions.py` maps numeric fault codes as follows:

| Raw code | Current display label |
| --- | --- |
| `0` | No fault |
| `1` | AG |
| `4` | ABG |
| `7` | ABCG |
| `8` | AB |
| `11` | ABC |

Numeric formatting is normalized first, so `1.000000000` becomes `1`. Unknown nonzero values are returned as their raw text, not guessed. This is the app’s current mapping, validated here for code `1` against the example’s MM results row; it should not be described as a universal PSCAD fault-code standard without further evidence.

Expected identity for the concrete plotting example is therefore:

```text
case=C1_F01, run=1, group=MM_66_WTT31
waveforms: STR_A.if15_x86/STR_A_r00001.*
fault/event metadata: HKW.if15_x86/Statistic_01_01.out, row Run#=1
fault label: AG
```

The current renderer’s title logic should include `Fault: AG` (as well as event time and trace details); the exact event-time formatting is controlled by the renderer.

## What this repository already does

The embedded plotting engine already contains an opt-in PNI path:

1. `ProjectDiscoveryService` recursively inventories `.inf` files under `Case_folder`. When `pni_case_mode=True`, `RunAvailabilityService.build_index` groups member paths by logical case folder and run number, producing a set/tuple of candidate `.inf` paths for that case/run. See `ProjectDiscoveryService.discover` and `RunAvailabilityService.build_index` in `src/pscad_plotter_app_v3/services/project.py`.
2. `case_run_from_inf_path` uses the directory after `Case_folder` as the logical case in PNI mode, while retaining the numeric run suffix. See `case_run_from_inf_path` in `src/pscad_plotter_app_v3/services/project_conventions.py`.
3. `resolve_inf_path_for_group` parses candidate `.inf` descriptors and requires exactly one whose `Group` matches the requested MM element. It raises on missing or duplicate group ownership rather than silently choosing a member. See `resolve_inf_path_for_group` in `src/pscad_plotter_app_v3/services/project_conventions.py`.
4. `MatplotlibRenderer.render` resolves the owner `.inf` before looking up run metadata. In PNI mode, it collects every `Statistic*.out` directly inside member output directories under that same logical case, sorts the paths, and merges rows by run. PNI mode on a standard non-nested layout stays owner-local. See `renderer.py` and `project_conventions.py`.
5. The first matching row supplies event times and other fields. A blank or NaN fault field is filled from the first nonmissing label; the first nonmissing label wins conflicts. Missing run/fault metadata adds no fault text to the plot title or filename. `parse_stat_rows` normalizes decimal-formatted codes through the shared fault-code map, and the filename-derived report heading uses that same map. See `project_conventions.py` and `renderer.py`.

The Results Analysis app stores the project-specific setting in `AppSession`; `main_window` passes it through `actions.py` to scan, batch creation, and rendering. `analysis_engine.load_plotter_catalog` forwards it into `ProjectDiscoveryService.discover`, `RunAvailabilityService.build_index`, and `MatplotlibRenderer`. The lower-level plotting engine’s PNI argument defaults to off. If the target is the standalone plotting app or another wrapper, its UI/session and every discovery/render entry point must pass the PNI flag; engine support alone does not make a caller PNI-aware.

## Verified renderer update — 2026-10-26

The former first-sibling lookup happened to work for the supplied example: HKW owns the only `Statistic*.out` under `C1_F01`, and its run-1 code `1` maps to `AG`. The risk appears when a logical case has multiple statistic files. A temporary PNI case reproduced it: STR_A owns the requested MM group, HKW has a NaN fault row, and later members contain a decimal-formatted valid code plus a conflicting code. Before the fix, the renderer stopped at HKW's first-sorted file and returned `nan`, ignoring the later `AG` row.

The renderer now keeps the selected group-owner `.inf` as the waveform source, then reads all member statistic files in that logical case and matches rows by run. It applies the existing Analysis policy: the first sorted row supplies event/other fields, a missing fault label may be filled from the first nonmissing label, and the first nonmissing label wins conflicts without a warning. A missing row or all-missing fault metadata produces no fault label. Case-scoped discovery prevents another logical case's same-numbered run from contributing metadata. PNI-off lookup remains owner-local.

## Regression coverage

Existing tests cover PNI run aggregation (including different member counts), unique/ambiguous MM-group ownership, and Results Analysis statistic aggregation. A focused renderer regression now runs synthetic temporary cases where the waveform owner differs from the statistic-file owners. It exercises `MatplotlibRenderer.render` through owner selection and the metadata/title/filename path, with the final drawing step stubbed. It verifies the selected owner, title and filename fault labels, first-row event time, NaN fallback, first-nonmissing conflict resolution, same-run case isolation, decimal-formatted fault codes, missing run metadata, and PNI-off behavior. The test writes only under pytest's temporary directory and does not read or write the supplied example.

## Source references

All paths below are relative to the repository root unless marked otherwise.

- Example workspace/projects and raw case outputs: `Original_examples/07_PNI_example_case/`
- Concrete run metadata: `Original_examples/07_PNI_example_case/Case_folder/C1_F01/HKW.if15_x86/Statistic_01_01.out`
- Concrete STR_A group descriptor: `Original_examples/07_PNI_example_case/Case_folder/C1_F01/STR_A.if15_x86/STR_A_r00001.inf`
- Fault-label cross-check: `Original_examples/07_PNI_example_case/Results/MM results.csv` (search row `C1_F01_STR_A_MM_66_WTT31_1`)
- PNI case/run and fault-code conventions: `01_App/src/pscad_plotter_app_v3/services/project_conventions.py`
- PNI run index: `01_App/src/pscad_plotter_app_v3/services/project.py`
- Plotter metadata lookup and plot labels: `01_App/src/pscad_plotter_app_v3/services/renderer.py`
- PNI unit tests: `01_App/tests/test_pni_case_support.py`; general statistic-label tests: `01_App/tests/test_plotting.py`
- PSCAD Help source: `C:\Users\AndreyNikishin\PSCAD_Docs\converted_chm_obsidian_vaults\ol-help\topics\PSCAD\Parallel_and_High_Performance_Computing\Electric_Netwrok_Interface_(ENI).md`, heading **Parallel Network Interface (PNI)**. It documents the conceptual model: one electric network may be split into separate case projects/EMTDC processes linked by PNI and run from one workspace. It does **not** specify the example’s `Case_folder` naming, `.inf`/`.out` filenames, statistic-file placement or fault-code mapping; those findings above are direct observations from the supplied example and this repository.
