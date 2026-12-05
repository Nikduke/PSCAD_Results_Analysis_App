# PSCAD Results Analysis Methods

Last reviewed: 2026-11-05

This document describes the methods implemented by the current app. It is a code-level description of the data flow and calculations, not a replacement for the PSCAD model specification or an engineering acceptance standard.

The main implementation modules are:

- `src/results_analysis_app/project_config.py` - project timing, frequency, voltage, and `Um` inputs.
- `src/results_analysis_app/scanner.py` - project discovery, NonConv proposals, and PSCAD-log high-voltage proposals.
- `src/results_analysis_app/voltage_envelope.py` - raw waveform reads, high-voltage checks, per-run envelopes, and envelope workbook data.
- `src/results_analysis_app/resonance_checks.py` - Stress, Late Growth, and No-settle Growth checks.
- `src/results_analysis_app/rms_analysis.py` - project-specific RMS selection, Real RMS/legacy method switching, and RMS batch rows.
- `src/results_analysis_app/real_rms.py` - creator-style instantaneous LGp/LLp to one-cycle RMS conversion used by the Real RMS method.
- `src/results_analysis_app/sustained_sdpf.py` - chronological Sustained SDPF stress assessment, rank-sorted manual-plot summary, and compact result persistence.
- `src/results_analysis_app/sustained_sdpf_heatmap.py` - project-specific incidence aggregation and report-ready heatmap rendering from persisted Sustained SDPF observations.
- `src/results_analysis_app/common.py` - shared cancellation, logging, boolean normalization, and atomic workbook helpers used by workflow stages.
- `src/results_analysis_app/envelope_chart.py` - Excel envelope and resonance charts.
- `src/results_analysis_app/analysis_engine.py` - event and resonance plot batches, embedded waveform rendering, and Excel exports.
- `src/pscad_plotter_app_v3/services/plot_execution.py` and `plot_naming.py` - bounded plot-worker policy/execution and shared time-range filename tokens.
- `src/results_analysis_app/reporting.py` - DOCX report assembly from generated outputs.

## 0. Operating regimes and source of truth

The app has five execution regimes. They share data contracts but are not
interchangeable:

1. **Project/session** restores the UI session and project-keyed settings,
   exclusions, dashboard catalogs/selections, and status.
2. **Scan/catalog** validates the compact project scan cache, discovers changed
   inputs and dashboard figures, and optionally refreshes Excel dashboards.
3. **Envelope/check** reads raw PSCAD data, applies exclusions, creates
   envelopes, performs the High Voltage gate, and calculates the selected
   checks.
4. **Batch/render/report** converts selected results into MM plot batches,
   rendered plots/exports, RMS plots, Sustained heatmaps, and DOCX reports.
5. **Rebuild-only** recreates charts, heatmaps, or reports from valid saved
   artifacts without rerunning unrelated waveform analysis.

`Run analysis` connects regimes 3 and 4 through the existing action functions.
The step buttons expose narrower operations. A later stage must consume the
current output of an earlier stage; it must not silently interpret a missing,
obsolete, or incomplete cache as a valid empty result.

Dashboard Excel refresh is a separate operation: `Dashboards update` calls
Excel `RefreshAll`, whereas `Scan figures` reads/catalogs the saved dashboard
files. Refresh discovers workbooks recursively under `Dashboards`, including
scope-specific envelope folders. `Run analysis` and report rebuilding do not
refresh dashboard data.

The source code and focused tests are authoritative. The compact cache
versions currently governing invalidation are: project scan **9**, project
analysis **1**, envelope run-data **2**, envelope manifest **3**, RMS result
selection **5**, Sustained result JSON **19**, Sustained summary workbook **4**,
plot batch manifest **4**, report manifest **2**, RMS report layout **3**,
Sustained report layout **4**, and embedded plotter SQLite/MM caches **3/3**.
The optional envelope run-data cache persists compact derived arrays only; raw
PSCAD waveform arrays are never persisted.

## 1. End-to-end method

For each selected project, scope, and voltage, the app follows this sequence:

1. Read or restore the project scan. The scan identifies `.inf` run descriptors, project timing, frequency, voltage levels, existing outputs, NonConv proposals, and (when available) PSCAD-log high-voltage candidates.
2. Resolve the selected voltage configuration from `Input_Data_PSCAD*.xlsx` and `.inf` signal prefixes. When an `MM_blocks` row has `Un`, that nominal value is the selector, envelope, and report key; the row's `Group` MM prefix supplies the waveform-routing key and is preserved in the source `MM_name`. Thus `Group=MM_23_*`, `Un=230` is analyzed once under `230 kV`, with waveform reads still routed through `MM_23`. Report image discovery also uses that mapped `Group` prefix for generated event and Sustained SDPF, RMS, and resonance plots, while report titles and captions retain `Un`. A prefix without a matching workbook configuration remains discoverable for manual `Um` entry. Saved selections, manual `Um` values, High Voltage include overrides, and old High Voltage proposal rows keyed by an alias prefix are normalized to the unique configured `Un`; conflicting alias and nominal overrides stop envelope building with an actionable Settings warning.
3. Apply the selected Manual and NonConv exclusions before submitting waveform work. High Voltage rows are checked against raw waveforms during the build itself; an unchecked High Voltage row creates an exact include override.
4. Reuse source/signature-valid derived run data when the project cache is enabled. For cache misses, read the selected raw `.out` channels, check high voltage, and create a chronological rolling envelope for every surviving case/run/bus and measurement type. Current scope, bus exclusions, and High Voltage include overrides are applied after cached data is loaded.
5. Merge the per-run phase candidates into the base `MM_<voltage>.xlsx` workbook, where `<voltage>` is the resolved nominal key (workbook `Un` when present), preserving the source Case, Run, fault type, and actual MM group name for each phase and for the overall maximum.
6. When the project-specific **Create voltage-envelope dashboard files** option is enabled, write `LGp.csv` and `LLp.csv` representative curves for each selected scope under `Dashboards/Envelope/<scope>/`. Also write `RunEnvelopePeaks.csv.gz` with one row per logical Case/Run/MM, using each run's filtered ranked envelope before cross-run merge. Its LGp/LLp `Max_all` values at ranks 2 and 10 are rounded to 0.1 kV and map to the fixed 0.004 s SFO and 0.020 s TOV grid points. The companion is generated only on the fixed 0.002 s envelope grid; otherwise the app logs a scope warning, keeps writing the representative CSVs, and invalidates a prior manifest-owned companion. If no eligible ranked LGp/LLp values exist, it logs the scope-level skip, leaves the companion absent, and still writes the representative CSVs. An existing companion is replaced only when the current manifest verifies app ownership; otherwise it is preserved and reported. Unknown fault labels and unavailable LG/LL metrics stay blank. The representative CSVs combine selected voltages and preserve governing Case/Run/fault/MM attribution. All three files use the same run, exclusion, and high-voltage filtering as the envelope build. Turning the option off leaves existing files untouched. `Dashboards update` recursively refreshes existing Excel workbooks under `Dashboards`; it remains a separate user action.
7. If enabled, run the Stress/Late/No-settle checks from the chronological per-run envelope data already loaded from cache or raw sources. If Sustained SDPF is enabled, use cached Sustained result rows when valid, otherwise assess each raw fixed phase/pair during the same worker read; no second `.out` pass is performed. If RMS is enabled, preserve the selected MM elements, LG/LL quantities, and switching-time filters from the project MM catalog. The catalog selects the governing Case/Run/MM rows using the existing reported RMS columns. With **Real RMS** enabled (the default), recompute only those selected rows from instantaneous `LGp`/`LLp` channels using the creator's one-cycle, half-cycle-update RVC method, then pass the method metadata to the existing renderer. The app does not scan every eligible raw run for a second ranking. With Real RMS disabled, use the reported `LGr`/`LLr`/`LGrm`/`LLrm` catalog values exactly as before; no raw waveform reread is needed. The UI-held catalog is reused when current, otherwise the connected run loads it once and reuses it for RMS selection, batch creation, rendering, and report text. RMS logs record the active filters, catalog-selected row count, selected source-run count, enriched/fallback row counts, and missing/failed sources.
8. Write the base workbook, resonance workbook, combined Excel charts, compact Sustained SDPF JSON metadata, rank-sorted Sustained SDPF summary workbook, plot batches, rendered waveform plots, and DOCX reports through the selected workflow steps. Automatically generated waveform plot batches request Excel exports by default; the Settings option `Create automatic Excel waveform exports` can disable those `.xlsx` writes without changing the PNG plots or analysis results.

Cache misses for the selected voltage levels submit raw-read jobs concurrently through one shared bounded process pool. The pool cap is shared across voltages, so concurrency does not multiply the configured worker count. The automatic worker setting selects the ceiling of 80% of detected logical CPUs, capped at 60 and reduced when fewer runs exist. A positive manual value remains available when a machine or workload needs a different balance. This scheduling and caching behavior does not alter envelope, resonance, exclusion, or Sustained SDPF calculations.

### 1.1 Analysis paths and selection rules

The app has several distinct analysis paths. Their inputs, qualification rules, and selection rules must not be mixed:

| Analysis path | What is analysed | Finding/ranking rule | What is selected or written |
|---|---|---|---|
| High Voltage | Every finite raw LG and LL phase/pair sample against `high-voltage factor × Um × sqrt(2)` | Any exceeding phase excludes the complete Case/Run/MM bus from both measurements; this is an exclusion gate, not a severity ranking | Detailed exclusions in the envelope workbook and consolidated UI rows |
| Representative envelope | Per-phase centered half-cycle rolling absolute envelopes, then the ranked cross-case representative rows | Source phase rows are ranked by magnitude and aligned by rank; the merged maximum keeps its source provenance | `MM_<voltage>.xlsx` and combined Excel envelope charts |
| TOV, SFO, and SA event selection | The representative envelope workbook at one configured event time | Select the nearest valid row within `0.001 s` (`LLp` for TOV/SFO, `LGp` for SA); this is plot/report row selection, not a new compliance test | Event batch rows, envelope values, waveform plots, and report text |
| RMS | The selected project MM elements, LG/LL quantities, switching-time selection, and `.inf`-backed Case/Run/MM/voltage rows. The catalog's existing RMS columns choose the governing rows; Real RMS then recomputes only those rows from instantaneous `LGp`/`LLp` data for plots/reports. | `Input_Data!B5` values `Sequential` and `None` use sorted discrete switching-time values (all selected by default); other values use an inclusive start/end range (defaulting to the available minimum/maximum). A row qualifies when any available `Tswitch_a/b/c` value is inside the selection. For each selected voltage and quantity, choose one reported maximum and one reported minimum after excluding minimums at or below `0.05 pu`; LG pu uses `voltage / sqrt(3)`, LL pu uses `voltage`. The Real RMS toggle is project-specific, defaults on, and off selects the legacy catalog method. | Separate `RMS_LG`/`RMS_LL` batches and value-only `[kV]` annotations under `Plots/Generated/<scope>/RMS/LG|LL/`; batch metadata carries the method and frequency, and report text identifies the method. If a selected raw source is unavailable, that row falls back to the catalog value. A report-only rebuild with no raw `.inf` inventory uses the same catalog fallback. |
| Post-event Stress | Chronological per-run envelope `E(t)` after release/manual start | Keep positive-area findings and rank by `A_post = integral(max(E - Vlim, 0))` | Top N per `(check, voltage, measurement)` in `Resonance_Checks.xlsx` |
| Late Growth | Smoothed chronological envelope after release/manual start | Positive-slope and relevance gates, then rank by `(sigma, growth ratio, positive fraction, tail p95 / Vlim)` | Top N per `(check, voltage, measurement)` and result plots |
| No-settle Growth | Smoothed post-guard envelope when automatic release is not found | Positive-slope and relevance gates, then rank by `(sigma, positive fraction, longest positive-growth window, growth ratio, end p95 / Vlim, area)` | Top N per `(check, voltage, measurement)` and result plots |
| Sustained SDPF | Each raw fixed LG phase and LL pair independently, using complete-cycle absolute-peak metrics plus a chronological positive/negative full-wave envelope | A candidate must pass both the physical-duration and consecutive-complete-cycle conditions using the maximum absolute peak in each complete cycle. Actual SDPF and Safety-margin-only Case/Run/MM populations are selected independently by three optional views: highest voltage sustained for T, normalized full-wave excess area, and longest continuous full-wave duration | Up to three representatives per population (up to six per voltage) for the report/plot, plus all observations in the compact JSON and ranked summary workbook |
| Sustained SDPF heatmap | Persisted Case/Run/MM flags only; no waveform reread or recalculation | LGp/LLp and all fixed-path flags are OR-merged for one Run × MM observation; deep-violet heatmap outlines show the highest incidence percentage in the priority category but do not select a new engineering finding | Project-specific PNG presentation and report figures |

The `Resonance_Checks.xlsx` Top N selection is independent for each check, voltage, and measurement type. Sustained SDPF selection is independent from TOV/SFO/SA and from the resonance checks: a case selected by one path is not automatically selected by another. A Sustained SDPF summary row can therefore exist for a non-candidate observation. A governing waveform report subsection is created only when that voltage has a selected qualifying candidate; valid heatmaps can still appear in an incidence-only Sustained SDPF section.

## 2. Input data and identity

### 2.1 Run and channel mapping

Each PSCAD run is represented by an `.inf` file under `Case_folder`. The shared waveform reader parses its `PGB`, `Desc`, `Group`, and `Units` descriptors.

For a descriptor with PGB number `n`, the legacy PSCAD mapping is:

```text
output file number = floor((n - 1) / 10) + 1
output column      = ((n - 1) mod 10) + 1
```

The corresponding output file is `<inf stem>_<file number:02d>.out`. The first `.out` column is time. The app groups all requested columns belonging to one output file and reads that file once for the run. Only the time column and requested signal columns are loaded.

If requested waveform text cannot be converted to a number, the error includes the source `.out` path and NumPy's row, column, and token details. The full-row fallback reports the physical source line, column, and token. Raw `.out` files are not modified, and malformed rows are not silently skipped.

Run identity comes from the `.inf` filename parser and is represented as `(Case, Run)`. A bus identity is the MM `Group`, for example `MM_161_...`. A voltage-specific High Voltage identity is `(voltage, Case, Run, MM bus)`.

#### PNI case layout

When the project-specific **PNI cases -- combine subsystem projects** option
is enabled, the app treats `Case_folder/<logical-case>/` as one PSCAD case
and groups all nested subsystem `.inf` files by their run suffix. The expected
shape is `Case_folder/<case>/<subproject-output-dir>/<subproject>_rNNNNN.inf`;
the logical identity is `(case-folder name, run number)`, with a tuple of
member `.inf` paths for each run. The mode is off by default and is part of
the project scan and envelope signatures, so toggling it does not reuse a
standard-layout scan or envelope manifest.

The PNI sample has 13 subsystem output directories under `C1_F01`, with runs
1-50 in each (650 member `.inf` files). Thirteen is sample-specific, not a
required count: members are discovered per logical case and run, and their
counts may differ across cases or projects. The 13 paths for a sample run are
not treated as 13 independent cases and their waveforms are not concatenated. For a
requested MM bus, the reader matches the `.inf` descriptor `Group` and reads
that member's associated `.out` channel. A bus found in no member is an error;
a duplicate bus definition across members is reported as ambiguous instead of
silently choosing one. The supplied `Results/MM results.csv` has 68 buses for
`C1_F01`, each owned by one of the 13 `Project name` values; its existing
Case/Run/Bus columns remain the catalog identity and no Multi-run component is
required.

The sample's `Statistic_01_01.out` is in the `HKW` member directory and uses a
header-first table. PNI parsing assigns it to the enclosing logical case and
deduplicates member statistic rows by `(Case, Run#)`. Fault labels throughout
the scan, envelope provenance, exclusions, Sustained results, and report
headings are keyed by case-insensitive `(logical Case, Run#)`, so the same run
number can carry different fault types in different cases. For duplicate PNI
statistics, a missing label in the retained row is filled from the first
non-empty label for that logical case/run; other statistic columns retain the
first row. If duplicate rows contain conflicting non-empty fault labels, the
first label in deterministic Statistic-file order wins, and the app currently
does not warn about the conflict. Synthetic regression coverage verifies
missing-label fallback, different fault labels for the same run number in
different cases, and normalization of numeric fault code `7.000000000` to
`ABCG`.

The embedded plotter uses the same logical-case/run scope. It resolves the
requested MM group's owning `.inf` first, then reads every `Statistic*.out`
directly inside that logical case's member output directories, in sorted path
order. The first row supplies event times and other fields; a blank or NaN
fault field is filled from the first nonmissing label, and the first
nonmissing label wins conflicts. Missing run or fault metadata adds no fault
label to the plot title or filename. With PNI mode off, the renderer keeps its
owner-local statistic-file lookup.

Known numeric fault codes use the mapping below. Missing values remain blank;
unknown non-empty values remain raw rather than being guessed. The plotter
suppresses the `No fault` label from titles and filenames, while the Analysis
fault table stores code `0` as `None`. The supplied PNI sample contains raw
outputs only for `C1_F01`; raw waveform integration for every logical case has
not been validated against a full multi-case PNI project.

The supplied PNI Excel dashboards are consumers of the standard result CSVs,
not of subsystem `.out` files: `Currents & Initial power.xlsx` queries
`Results/CB results.csv`, and `Overvoltages & Initial voltages.xlsx` queries
`Results/MM results.csv`. Preserve those CSV schemas and relative folder
convention. The app's dashboard refresh handles Excel workbooks only;
`Dashboard_energisation.pbix` is not scanned/refreshed by the app.

### 2.2 Project timing, frequency, and voltage

`Input_Data_PSCAD*.xlsx` is read from the project root:

- `Input_Data` supplies `Frequency`, `Final duration`, and the project `Switch type` in cell `B5` when present. Cell `B16` is the frequency fallback location. The scan stores the switch type with the project metadata so the RMS selector does not reopen the workbook.
- `MM_blocks` supplies the voltage/`Un` and `Um` values and identifies the MM bus prefix.

If a project configuration is incomplete, voltage prefixes can still be discovered from `.inf` groups and `Um` can be supplied as a project-specific Settings override. Envelope processing first detects frequency from waveform zero crossings. If that fails, the project-specific **Auto from Input_Data!B16** option (on by default) uses the automatically read project frequency; with the option off, the saved per-project manual fallback is used. The shared Settings fallback (default 50 Hz) is used only when the selected project fallback is unavailable. The shared fallback remains editable regardless of which project is active. Real RMS uses the same resolved project fallback to locate the fundamental zero crossings; it does not change the selected switching-time or MM-element filters.

### 2.3 Fault type mapping

`Statistic*.out` files are read once per build. Standard numeric tables are parsed through NumPy's text reader; files that do not match that shape use the legacy pandas parser. Parsing is sequential below 1,000 statistic files and uses a separate four-worker maximum pool for larger sets. Fault labels are mapped by case-insensitive `(Case, Run#)` keys across the statistic tables; PNI uses the enclosing logical case. When PNI member rows are deduplicated, a missing retained fault label is filled from the first non-empty label for that case/run, while the first row's other statistic fields are retained. Conflicting non-empty labels resolve to the first label in deterministic Statistic-file order; there is currently no conflict warning. The PNI regression test covers blank-label fallback and reuse of a run number across different logical cases. The current numeric fault mapping is:

| Statistic value | Displayed fault type |
|---:|---|
| `0` | `None` |
| `1` | `AG` |
| `4` | `ABG` |
| `7` | `ABCG` |
| `8` | `AB` |
| `11` | `ABC` |

### 2.4 Run-envelope peak CSV contract

When dashboard CSV creation is enabled and the envelope step is `0.002 s`,
each scope can contain `Dashboards/Envelope/<scope>/RunEnvelopePeaks.csv.gz`.
It is a gzip-compressed UTF-8 CSV with this exact column order:

```text
Case,Run,Fault_type,MM_ID,LG_SFO_kV_peak,LG_TOV_kV_peak,LL_SFO_kV_peak,LL_TOV_kV_peak
```

Each row represents one logical `(Case, Run, MM_ID)` in the selected scope.
The four peak fields are in kV peak, rounded to `0.1 kV`. They come from the
filtered per-run ranked envelopes before cross-run representative merging:
`SFO` uses rank index `2` (`0.004 s`) and `TOV` uses rank index `10`
(`0.020 s`) on the fixed `0.002 s` grid. The indices describe positions in the
ranked envelope, not elapsed-time lookups. A metric that cannot be obtained
(for example, an unavailable LG/LL measurement or a run shorter than the
required rank) is blank. `Fault_type` is blank when no label is available. A
row with no eligible LG or LL peak is omitted. Ordinary and PNI layouts use
the same logical Case/Run schema; PNI subsystem contributions are consolidated
under their logical case and run.

The app applies the envelope build's run selection, exclusions, and high-
voltage screening. A non-`0.002 s` step skips this companion with a scope
warning while `LGp.csv` and `LLp.csv` are still written. An existing peak file
is replaced or removed only when its current file fingerprint matches the
app's ownership record; a changed or unmanaged same-name file is preserved and
reported. Turning dashboard CSV creation off leaves existing files untouched.

## 3. Exclusions and high-voltage method

### 3.1 Manual and NonConv exclusions

Manual rules are Case/Run/Bus matchers. Blank fields are wildcards; a completely blank row is ignored. The editable `Run` and `Bus` cells accept comma-, semicolon-, or newline-separated values. The normalizer expands the listed runs and buses into individual exact rules (the Cartesian product when both fields contain lists), deduplicates them, and keeps the matcher scalar. Run ranges are not inferred. NonConv proposals come from `CB_*.out` summary files:

- `CB_IIp` is flagged when `abs(value) > 400` by default.
- `CB_IIr` is flagged when `abs(value) > 200` by default.
- Non-numeric, NaN, and non-finite current values are also reported.

NonConv rules are applied at Case/Run scope across buses. Matching runs are removed before raw voltage workers are submitted.

### 3.2 PSCAD-log proposals

When `PSCAD_log.txt` contains a treated warning matching:

```text
WARNING: <case> - <MM bus> has very high values
```

the project-opening scan locates every matching run, reads only the relevant LGp/LLp waveform columns, and records one maximum per Case/Run/MM bus. The configured limit and `Um` then classify those maxima into High Voltage rows. Therefore `PSCAD log` identifies the origin of the proposal; it is not a text-only decision.

If no PSCAD log exists, no log-derived proposal scan is performed during project opening. The full envelope build still performs its own raw waveform high-voltage check for all selected runs.

Detected High Voltage rows are reconstructed only from the current project's scan. The session stores only explicit include overrides, and each scan removes overrides whose exact voltage/Case/Run/MM key is no longer present. This prevents a stale session entry from appearing as an `Analysis` finding for another project and keeps detection data in one source of truth.

### 3.3 Authoritative envelope high-voltage check

During the envelope build, the limit is:

```text
HV limit = high-voltage factor × Um × sqrt(2)
```

The default factor is `5.0`. For every selected run, the app checks both `LGp` and `LLp`, and every phase channel belonging to each bus. For each phase it computes `abs(raw waveform)` and compares every finite sample with the limit.

If any one phase exceeds the limit:

1. a detailed exclusion record is created with measurement, signal, source `.out` file, excluded sample count, maximum absolute value, and limit;
2. the bus is marked high voltage for that Case/Run;
3. that bus is removed from both the LGp and LLp envelope candidates for that Case/Run.

This build-time scan is the authoritative all-case check and can find violations absent from the PSCAD log. The UI consolidates rows by voltage/Case/Run/MM bus and shows `PSCAD log`, `Analysis`, or `Both`. An unchecked UI row stores an exact include override, allowing that voltage/Case/Run/MM bus through the automatic threshold check on the next build.

The workbook sheet `High voltage exclusions` retains the established detailed columns:

```text
Case, Run, Fault_type, MM_name, Measurement, Signal,
File, Excluded_values, Max_abs, Limit
```

The UI source column is intentionally an application-level consolidated view; it is not added to this workbook schema.

## 4. Envelope construction

### 4.1 Per-run waveform preparation

For each surviving run and MM bus, the app gathers phase arrays for `LGp` and `LLp`.

- If all phases share the same time base, NumPy arrays are processed directly.
- If phase time bases differ, they are outer-joined by time and processed through the common DataFrame path.
- A phase with no finite/non-trivial signal is dropped. A bus with no remaining phase data produces no envelope row.

The detected frequency is taken from waveform zero crossings when enough crossings are present. Otherwise, the project-specific frequency source is used: `Input_Data!B16` when **Auto from Input_Data!B16** is enabled (the default), or the saved manual project fallback when disabled. If the selected project fallback is unavailable, the shared Settings fallback is used. The build log states the precedence and fallback source, and records when the fallback is actually used. The raw sample interval is the median positive time difference.

### 4.2 Rolling and resampling

For each phase, the app first takes the absolute value and applies a centered rolling maximum. The rolling window is one half-cycle:

```text
window samples = max(1, int((1 / (2 × frequency)) / raw dt))
```

The result is sampled onto a regular grid using the configured envelope time step (default `0.002 s`).

The envelope end is automatic by default:

- `Use project duration` uses `Input_Data` `Final duration`.
- Every run is capped again at its own last finite waveform time.
- Clearing the option enables a manual upper limit; the project duration remains an upper cap when it is shorter.

For mixed-length results, a run ending at `0.5 s` contributes only through its available end while a run ending at `1.0 s` contributes through `1.0 s`. Missing tail rows are represented as NaN/missing data, not zeros. The merge ignores those missing rows, so the short run cannot create an artificial zero envelope. When phases within one run have different ends, the common valid time range is used; normal PSCAD output has equal phase lengths.

### 4.3 Representative envelope merge

The per-run phase envelopes are merged separately for phase A, B, and C. The current method follows the original representative-envelope algorithm:

1. sort each source phase envelope by descending magnitude;
2. align the ranked source rows by the synthetic envelope index;
3. take the maximum across sources at each ranked position;
4. carry the Case, Run, MM name, and mapped fault type from the source that supplied that maximum.

The workbook `Time (s)` column is therefore the regular representative-envelope index (`row × envelope time step`) after this ranking operation. It is not the original timestamp of one individual case/run. The intermediate per-run data used by the resonance checks remains chronological.

`Max_all` is the row-wise maximum of `Max_A`, `Max_B`, and `Max_C`; its Case/Run/fault/MM provenance comes from the phase that supplied `Max_all`. Ties retain the existing stable source-order behavior.

### 4.4 Envelope workbook and charts

Each selected scope/voltage writes:

```text
Voltage_envelope/<scope>/MM_<voltage>.xlsx
```

The base workbook contains `LGp`, `LLp`, `NonConv cases`, and `High voltage exclusions`. Headers are frozen/filtered and the existing workbook structure is kept. Excel's native AutoFit is applied to used columns through the already-packaged Excel automation support.

The combined chart workbook is a copy of the base envelope workbook with an Excel XY chart. It plots `Max_all` from the LGp and LLp sheets and adds event labels for SFO/TOV (and optionally SA). Chart x limits are the smaller of the configured/project chart limit and the available generated data duration. Envelope chart settings are separate from envelope-build duration, although both default to project duration when automatic mode is enabled. The checked-by-default **Move labels to avoid overlap** option applies to all selected projects. After Excel renders the chart, the first pass keeps each label tied to its original data point and searches vertically at the original X position, using the LL/LG placement hierarchy and fixed 5-point clearance from traces, plot edges, chart objects, and other labels. The first LL label is placed at the highest valid Y; when its first-pass placement is valid, it is reserved for the second pass. The second pass checks connector lines against other label boxes and tries the other participant vertically at the same X, repeating only while the total conflict count improves. Horizontal movement is used only as a first-pass last resort, searching left before right. If no valid position exists, the native position is retained. Clearing the option uses the original native label layout without either post-render movement pass; changing it requires rebuilding the combined charts.

## 5. Stress, Late Growth, and No-settle checks

### 5.1 Common analysis data

Checks run immediately after the per-run rolling envelopes are created and before the representative workbook merge. For each bus/run and each voltage type (`LGp` and `LLp`), the app forms a chronological envelope:

```text
E(t) = max(valid phase envelope values at time t)
```

Raw `.out` files are not reread. Each record retains its Case, Run, MM bus, voltage type, nominal voltage, time vector, and `E(t)`.

The analysis limit is:

```text
Vlim = nominal voltage × resonance limit multiplier
```

The default multiplier is `sqrt(3) = 1.7321`. This is intentionally based on the nominal voltage level, not the High Voltage `Um` limit.

The analysis guard time is:

```text
t_guard = SFO time + TOV time
```

with defaults `0.004 s + 0.020 s = 0.024 s`.

Before the checks, `E(t)` is smoothed with a trailing rolling 95th percentile. The window is the larger of the configured time window (default `0.020 s`) converted to samples and the minimum sample count (default `10`).

### 5.2 Release/recovery detection

With automatic release enabled (default):

1. search for the post-guard peak, preferring the first configured fraction of the post-guard interval (default `25%`);
2. after a candidate peak, search for a hold window (default `0.050 s`) where the smoothed level falls below `0.80 × peak` and does not rebound above `0.95 × peak`;
3. the first qualifying time is the release time and becomes `t_start` for Stress and Late Growth.

If no release is found, the No-settle check may be evaluated. With automatic release disabled, the manual analysis start time is used instead and No-settle is removed from the effective checks.

### 5.3 Post-event Stress

Stress is evaluated from `t_start` to the end of the available chronological record. It is reported only when the area above `Vlim` is positive:

```text
A_post = integral(max(0, E(t) - Vlim), t_start, t_end)
```

The result also records `T_above_post` as a diagnostic sample-count duration:

```text
T_above_post = count(E(t) > Vlim) × median positive dt
```

It is not an interpolated threshold-crossing duration and is not the ranking metric. Results are ranked by `A_post`.

### 5.4 Late Growth

Late Growth divides the post-start data into adjacent previous and tail windows. The window length is the larger of:

```text
growth window fraction × (t_end - t_start)
minimum sample count × median dt
```

The check computes the previous/tail p95 values, tail growth ratio, tail growth delta, fraction of positive successive changes, and a log-linear slope:

```text
sigma = slope of log(max(smoothed E(t), log floor)) versus time
```

The result must have positive slope and pass the configured relevance gate: sufficient positive fraction and either sufficient level over `Vlim` or sufficient growth ratio and absolute growth delta. Results are ranked by the complete tuple `(sigma, growth ratio, positive fraction, tail p95 / Vlim)` in descending order; the later fields are deterministic tie-breakers, not additional gates.

### 5.5 No-settle Growth

No-settle is considered only when automatic release detection is enabled and no release was found. It compares an early post-guard window with a final tail window using p95, growth ratio, growth delta, positive fraction, positive-window count, log slope, and area above `Vlim`. It uses the same positive-slope and relevance gate as Late Growth, with the full post-guard record used for the positive-fraction calculation. Results are ranked by `(sigma, positive fraction, longest positive-growth window, growth ratio, end p95 / Vlim, area from the guard time)` in descending order. The positive-window count is the longest consecutive run of positive successive smoothed-envelope differences; it is not a duration in seconds.

### 5.6 Ranking and outputs

Results are grouped independently by:

```text
(check, voltage, voltage type)
```

Only the configured Top N results per group are written (default `1`). The workbook is:

```text
Voltage_envelope/<scope>/Resonance_Checks.xlsx
```

It contains `Settings`, result tabs only for checks/voltage types with findings, and one chart-data sheet per result. If there are no findings, `Settings` is retained without empty result tabs.

Resonance charts use the same chart x-axis settings as envelope charts and are capped by each result's actual data end. A chart displaying `0.5 s` can therefore be a chart-axis setting even when the underlying analysis data extend farther; changing the chart x maximum does not rebuild envelope data.

### 5.7 RMS voltage analysis

RMS is a project-specific, optional analysis path. New projects enable the
existing Stress, Late, No-settle, and Sustained SDPF checks by default but keep
RMS disabled until the user selects MM elements. The first Analysis control is
an RMS checkbox plus popup: it is enabled only when the highlighted project is
also checked for the run and its catalog contains MM elements. The popup lists
the available elements alphabetically, with independent LG and LL quantity
checkboxes. A project can select any subset of elements and either quantity;
the choice is restored by canonical project path when the active project
changes.

The source is the project's already parsed/cached `Results/MM results.csv` catalog. The
bus name is the catalog's existing MM identity. For `Sequential`/`None` switch
types, the popup uses sorted checkbox-style times plus an **All switching
times** master checkbox. A plain click selects only that time; clicking the
sole selected time again clears it; Ctrl+click toggles a time alongside the
current selection. All times are selected by default. Voltage selection uses
the same interaction, with an **All voltages** master checkbox. For each
selected voltage and enabled quantity, the selector ranks the
selected rows and retains one maximum (`LGr [kV]` or `LLr [kV]`) and one minimum
(`LGrm [kV]` or `LLrm [kV]`). The catalog therefore remains authoritative for
the governing Case/Run/MM identity. With Real RMS enabled, only those selected
rows are recomputed from their instantaneous `LGp`/`LLp` channels for the
plot/report values; the application does not rerank every eligible raw run.
Minimum candidates with a reported or derived value at or below `0.05 pu` are
ignored. When a pu column is missing, LG uses `value / (voltage / sqrt(3))` and
LL uses `value / voltage`. Voltage levels are filtered explicitly; an empty
selection produces no RMS rows.

The selected maximum and minimum rows become separate `RMS_LG` and `RMS_LL`
batch rows using the existing MM renderer. When Real RMS is enabled, the batch
row carries its method and frequency metadata and the renderer replaces the
visible `LGr`/`LLr` trace with the creator-style RMS trace from instantaneous
data. If the selected raw source is unavailable, that row falls back to the
catalog trace and the log records the fallback. Each row sets exactly one of the
standard `annotate_max` or `annotate_min` flags; the renderer reports only the
global value with its unit, for example `87.5 [kV]`, and does not add an RMS
label, time, marker, or vertical line. No new plotting engine or binary
waveform format is introduced. Generated files are kept in
`Plots/Generated/<scope>/RMS/LG/` and `RMS/LL/`, with the corresponding batch
workbooks under `Plots/Plot_batch/`.

The report writes one `RMS` heading after the selected SFO/TOV/SA event
sections and before Sustained SDPF and resonance sections. Each selected
quantity/variant gets its own semantic heading: `Line-to-Ground RMS Voltage
Rise`, `Line-to-Ground RMS Voltage Dip`, `Line-to-Line RMS Voltage Rise`, or
`Line-to-Line RMS Voltage Dip`; LG and LL are not grouped under separate
subheadings. Before each figure, the report states the selected value and its
percentage relative to the steady-state `LLs [kV]` value from the same MM CSV
row. The LL reference is `LLs [kV]`; the LG reference is `LLs [kV] / sqrt(3)`.
Rise is `(value - reference) / reference × 100`, and dip is
`(reference - value) / reference × 100`. RMS is a diagnostic voltage study; it
does not qualify Sustained SDPF events or alter envelope, exclusion, or
resonance calculations.

## 6. Sustained SDPF stress

Sustained SDPF is an optional analysis selected beside Stress, Late, and No-settle. It supplements the ranked representative envelope; it does not change the existing envelope, TOV/SFO/SA, or resonance methods and it does not classify frequency content with an FFT or a 10--500 Hz rule.

The analysis runs while the normal envelope workers already hold the selected raw waveforms. It uses the same resolved project fallback as envelope analysis: auto `Input_Data!B16` by default, a saved per-project manual fallback when that option is disabled, then shared Settings only if the chosen project fallback is unavailable. It evaluates one fixed physical path at a time: LG `A-G`, `B-G`, `C-G`, and LL `A-B`, `B-C`, `C-A`. No maximum-across-phases series is used. The configured persistence requirement is a physical duration in milliseconds; the default is **20 ms**. The duration is not rounded to a cycle count. The app derives `required_cycles = ceil(duration × frequency)` and uses it as a minimum complete-cycle condition alongside the physical-duration condition. The setting is independent of the ordinary TOV event time. NaN/missing portions, missing cycles, and sub-threshold envelope intervals all break an event; missing tails are not replaced with zero.

The project sustained-TOV rule is peak-envelope based. For every complete cycle, the app calculates the positive and negative peak magnitudes and uses their maximum absolute value for screening. Therefore a violating positive peak, a below-limit negative peak, and a later violating positive peak remain a screening candidate when the absolute peak envelope stays consecutive; the lower opposite-polarity peak is retained for the separate full-wave severity calculation. Consecutive qualifying complete cycles form a candidate run. The first and last raw waveform threshold crossings of the run define its physical start, end, and duration; the absolute peak points define the piecewise-linear envelope used for qualification and `V_T`. A sustained event is registered only when the run contains at least `required_cycles` consecutive complete cycles and the interpolated waveform duration is at least the configured physical duration. A short event crossing a cycle boundary therefore cannot qualify solely because it touches two cycle bins. A missing cycle or data gap ends the event; a later run after the gap is separate. Raw sinusoidal zero crossings do not end an event because the sustained test is not applied to instantaneous signed samples. This deliberately rejects isolated fast-decaying events and leaves them to the existing SFO/AFO analysis. RMS is calculated and retained as a supporting diagnostic, but RMS alone cannot register a sustained TOV.

This is an explicit project persistence rule, not a claim that the result is the formal CIGRE TB 913 voltage-based assessment. The SDPF and `SDPF / 1.15` thresholds provide the project voltage criteria; the qualification flag, ranking, heatmap, and selected plots all use the fixed-path peak-envelope rule defined above. This module is intentionally independent of the ordinary TOV/SFO/SA event-row selection and of the Stress/Late/No-settle checks.

`SDPF_LG` and `SDPF_LL` are resolved through the embedded plotter `LimitService` from the `MM_blocks` sheet, one validated row per voltage level (with project plotter overrides applied). The Sustained SDPF Settings table labels these values `Input xlsx`; its RMS cells are editable per project and change the label to `Manual` when overridden. Source values are RMS. The displayed peak is `RMS x sqrt(2)`, and the safety threshold is `SDPF / 1.15` in both RMS and peak units. The analysis and the plotter use these same resolved values and conversions. Missing, invalid, or inconsistent voltage-level values produce a warning and skip that voltage rather than inventing a limit.

For each surviving Case/Run/MM and fixed phase/pair, the app records the raw maximum, the maximum peak and RMS diagnostic in the area-governing sustained event, the actual peak-envelope duration at the SDPF/1.15 threshold, the actual duration at the SDPF threshold, event start/end timestamps, derived cycle coverage, separate absolute and normalized full-wave excess areas for both thresholds, the longest continuous full-wave duration for both thresholds, the highest voltage sustained for the configured physical duration `T` at both thresholds, and the qualifying flags. `V_T` is calculated from the same chronological qualifying piecewise-linear envelope: `max(t0) min(E(t) for t in [t0, t0+T])`. Its cross-path ranking value is `V_T / actual SDPF peak limit`; an RMS-equivalent value is retained for reporting only. A short internal high spike therefore cannot determine `V_T` unless that level is held for all of `T`. The full-wave ranking envelope retains both polarity peak magnitudes with their true timestamps, sorts them chronologically, and connects them linearly. The report's Episode duration is the threshold-crossing duration of the selected qualifying event; the separate `*_longest_continuous_s` fields remain ranking metrics.

Path and result selection are separate levels. A fixed path is classified as `2` for an SDPF-limit candidate, `1` for a safety-margin-only candidate, or `0` for no qualifying sustained event. A Case/Run/MM belongs to Actual SDPF when any fixed path has `sdpf_exceeded = True`; otherwise it belongs to Safety-margin-only when at least one fixed path has `margin_exceeded = True`. A Safety-margin-only result may still contain brief instantaneous SDPF crossings. The relevant area and continuous-duration metric use the SDPF threshold for Actual SDPF and the SDPF/1.15 threshold for Safety-margin-only. The two populations are never compared in representative ranking. Within each population, the app independently selects `Highest voltage sustained for T` by normalized `V_T`, `Worst cumulative stress` by normalized full-wave excess area, and `Longest continuous duration` by full-wave continuous duration. The three controls are enabled by default and only affect representative plots/reports; all metrics and summary rows are always calculated. Case, Run, MM element, measurement, and phase provide deterministic tie-breakers only. If multiple criteria identify one Voltage/Case/Run/MM identity and fixed path, one waveform image is reused; a different fixed path or qualifying event remains a separate report row with its own metric provenance. Areas are calculated per qualifying event and are never summed across phases, LL pairs, or separated events. The rank-sorted summary workbook still contains every Case/Run/MM observation, including `No qualifying sustained TOV` rows, so it is an audit/selection table rather than a candidate-only table. If no phase/pair qualifies, no governing plot is selected; valid generated heatmaps can still appear in an incidence-only Sustained SDPF report section. Short events are not promoted to a sustained finding.

Persisted fixed-path populations are finite-value checked and their governing path is recomputed on load, so a stale or hand-edited governing copy cannot change ranking or plot selection. The JSON/result version is incremented when this method changes, so results from an earlier qualification implementation are not reused.

The complete Sustained SDPF configuration is in the dedicated **Sustained SDPF** Settings tab. It contains the **minimum sustained duration** in milliseconds (default `20 ms`), the three project-specific representative-ranking checkboxes (all enabled by default), resolved LG/LL limits, and the heatmap settings. It uses the same effective frequency source as envelope and RMS analysis, so frequency is not duplicated in this tab. That frequency derives the minimum complete-cycle requirement and reported cycle coverage during analysis. Changing only a ranking checkbox does not invalidate the engineering result cache: the persisted metrics can be reused to rebuild the selected plot batch and report. The limit table shows one LG and one LL row per voltage with editable RMS, calculated peak/margin columns, and a source column. Changing an RMS value changes the related calculated values immediately and requires rerunning the envelope build to recalculate results. Case-name tokens come from the scan's existing `.inf` inventory, while fault grouping uses the case-insensitive `(Case, Run#)` map read from all valid `Statistic*.out` files during the project scan.

Compact metadata is saved as `Voltage_envelope/<scope>/Sustained_SDpf.json`, including one source fingerprint plus compact source-directory roots, the physical duration setting, derived cycle coverage, fixed-path area/duration/`V_T` scalars, all six population/criterion references, and the applied settings/exclusion signature. The cache uses result version **19**; pre-version-19 result caches are stale and are rebuilt. It stores one canonical result plus a compact pool of only the additional selected Case/Run/MM fixed-path results and population-specific descriptors; flat selection aliases and embedded duplicate result objects are not persisted. Raw cycle samples, duplicated governing rows, and unused per-result signatures are not persisted; compact qualifying-event descriptors are retained so report metrics stay tied to their physical event. All persisted source paths are normalized relative to the project root with POSIX separators before fingerprinting; validation applies the same normalization on Windows. The same build writes `Sustained_SDpf_summary.xlsx` with two compact sheets: `Ranked cases` contains one row for each Case/Run/MM observation, including no-qualification rows, with a population rank, explicit Actual SDPF/Safety-margin-only population, governing fixed LG/LL measurement and phase, applied threshold, normalized excess area, longest continuous duration, highest sustained `V_T`, sustained peak, event timestamps, qualifying path list, and limit source. A small method block above the table records the result version, persistence duration, project frequency, and derived complete-cycle coverage. `Representative selections` lists the independently selected Case/Run/MM path for highest sustained `V_T`, cumulative stress, and longest continuous duration in each population; it is a selection aid, not a plot manifest. It deliberately does not include waveform arrays, raw source paths, RMS diagnostics, or plot settings. The source fingerprint is recomputed from file metadata once per scope when a later batch/report validates the result. Common-grid bus analysis indexes complete cycles once and reuses those boundaries for all finite phases; phases with gaps or different grids retain the safe general path. Plot batches reuse the existing MM renderer with the same SDPF and SDPF/1.15 peak lines used by the analysis and enable the standard violet TOV-window markers with the normal plot time range and marker spacing; no Sustained-specific `time_start` or `time_end` is added. Sustained batch rendering validates its settings/source and persisted selected rows and automatically rebuilds a stale or incomplete batch from the current persisted selections before rendering; it removes the batch only when no current qualifying selection remains. When a voltage has a qualifying candidate, reports add one concise `Sustained SDPF` section after the SFO/TOV/SA time-domain figures. The section contains a short selection-basis sentence, one compact selected-case table per population, and one plot per unique selected Case/Run/MM with Word figure cross-references and concise captions. If the three criteria select different cases, the table has three rows; if they select the same case and fixed path, the criteria are combined into one row. Valid-cache heatmaps are included in that section; when no representative waveform is selected, saved heatmaps appear in an incidence-only Sustained SDPF section instead. Report rebuilding reuses existing heatmap images without regenerating or deleting them. Heatmap observation parsing is performed once per voltage and reused for every enabled named heatmap set. During a connected analysis run, the validated payload is also reused across batch creation, plot rendering, heatmaps, and reports. Heatmap methodology and presentation are unchanged by ranking controls. A saved result is ignored when its settings, selected-descriptor structure, or recorded source fingerprint is stale; rerun the envelope/check build after source, limit, frequency, exclusions, or Sustained duration settings change. The result version is incremented whenever the qualification method or persisted result schema changes, so earlier cached results are not reused.

The same cache validator is used by Sustained batch creation, plot/heatmap rendering, and report generation. It checks the persisted result version, current settings, shared source fingerprint, per-voltage signature, and selected rows. The shared source fingerprint is checked once per scope and then reused for each voltage lookup. If validation fails, the workflow log states the reason, stale Sustained plot/heatmap outputs are removed, and no empty batch is written to represent the invalid state. A valid cache with no qualifying candidate remains an intentional empty representative result: the summary and valid-cache heatmaps may still expose observations, but no Sustained waveform plot is selected. Available generated heatmaps can still be included in an incidence-only DOCX section. Rerun the envelope/check build after changing source files, limits, frequency, exclusions, or Sustained settings.

### 6.1 Sustained SDPF incidence heatmap

The optional **Create Sustained SDPF heatmap** setting is project-specific and is effective only when the main Sustained SDPF analysis is selected. It does not read `.out` files or recalculate stress: the envelope build persists one compact, merged Run × MM observation per voltage alongside the existing governing result. LGp and LLp rows for the same Run × MM are combined with logical OR flags, so a finding in either measurement is retained.

Each cell represents the merged eligible Run × MM observations assigned to that visible Y/case/split cell. The observation flag is true when any fixed LG phase or LL pair passes the relevant threshold for the configured physical duration; after the flag is set, that Run × MM is counted once, not once per phase, pair, or measurement. LGp and LLp are OR-merged before this count. Eligible cells show two centered percentage lines: the top line is actual SDPF-limit incidence and the bottom line is inclusive safety-margin incidence, where margin means SDPF/1.15 and includes actual SDPF. Short or isolated events are excluded from the heatmap. Each percentage uses the eligible Run × MM count in that cell, so cells with no eligible data are distinct from eligible zero-incidence cells. Green means no qualifying exceedance, amber means margin-only candidates, red means any SDPF-qualified candidate, and grey means no eligible data. Actual-cell colour intensity is scaled separately against the largest nonzero actual percentage in the complete rendered layout; margin-only intensity is scaled separately against the largest nonzero margin-only percentage. This keeps the two severity channels readable without allowing inclusive actual-margin percentages to distort the margin-only scale. The footer gradients use those same maxima and label 0%, the midpoint, and the highest observed percentage with `max`; when a category has no observations, its numeric labels are replaced by `No actual exceedance` or `No margin-only exceedance`. A deep-violet outline marks the highest actual incidence percentage when any actual cell exists, or the highest margin-only incidence percentage when there are no actual violations; ties are marked consistently. Nonzero percentages below 1% are shown as `<1%` rather than `0%`; eligible zero-only cells show `0%` on both lines, while cells with no eligible data show `—`.

Heatmap presentation is saved per project as an ordered list of named sets. A project with fault classifications starts with one enabled **Faults** set; a project without faults starts with one enabled **Cases by <token>** set whose Y grouping is the first varying case-name part (for example, **Cases by S**). If no case-name dimension varies, the fallback is **All cases**. An explicitly selected MM-element view is labelled **MM elements** by default. **Add heatmap** clones the selected set; the name, order, enabled state, Y/X/Split dimensions, panel layout, and case limits can then be edited independently. MM-element grouping is an optional additional view, never the automatic fallback for a no-fault project. Each enabled set is written to a deterministic subfolder such as `01_Faults`, `01_Cases_by_S`, or `02_MM_elements`, and the set name is shown in the report. Renaming or deleting a set removes its obsolete output folder on the next rebuild.

The figure header identifies the voltage, optional set name, and the assessment criterion as `SDPF threshold exceedance (duration ≥ T ms)`, with em-dash separators and an optional `Split: <value>` suffix. The footer uses separate percentage gradients for safety-threshold-only and actual SDPF-limit exceedance, with labels tied to the highest observed percentage in the complete rendered layout (or a clear no-observation label), categorical swatches for no duration-qualified exceedance and no eligible Run–MM data, and an `Example` cell showing that the top percentage is actual SDPF-limit exceedance while the bottom percentage is safety-threshold exceedance.

Y grouping contains the engineering dimensions **Fault type** and **MM element**, plus case-name token dimensions and the explicit **None** option. Fault type and MM element are Y-only: they are never offered as X grouping or Split by values. A Fault type row aggregates all MM elements in the matching Case/Run; an MM element row aggregates all fault types in that Case/Run. The per-voltage result naturally contains only the MM elements observed at that voltage. Case-name tokens remain available for X grouping and Split by; when a token is selected as Y, its values become rows and that token is removed from the compact X identity. X grouping only orders and labels the resulting columns; it does not independently change observation membership. Because a Y token is removed from the compact identity, one visible column can intentionally represent cases that differ only in that Y token, while their Run × MM observations remain separate in the cell counts. Split by creates one figure for every observed token value and keeps only the cases belonging to that split, including zero-violation splits. Selecting **None** keeps one ungrouped row.

The generated PNGs are application-owned under `Plots/Generated/<scope>/Sustained_SDPF_Heatmap/<order>_<name>/`. When representative Sustained results exist, heatmaps are inserted at the end of that report section. A valid cache with no selected representative waveform still produces a standalone Sustained SDPF incidence section containing the available heatmaps. After changing layout settings, use `Rebuild heatmaps` to regenerate these PNGs from a valid saved JSON without rereading waveform files, then use `Rebuild reports` to include them in the DOCX. Report rebuilding reuses existing PNGs and does not regenerate or delete heatmap files. The heatmap is supporting distribution information, not a new compliance criterion. Combined pages show a `Page i/n` suffix only when the same split value continues across multiple files; when each file represents a different split, its `Split: <value>` title is sufficient. MM identifiers are rendered horizontally, and the technical `MM_HM` placeholder is presented as **MM elements** in figure and report titles.

When a matrix has many case columns, the renderer emits deterministic continuation panels rather than shrinking labels until they are unreadable. The project-specific **Max cases per heatmap** setting controls the panel size and defaults to 12; it is a practical default, not a fixed limit, so a project with 13 useful columns can set 13 (up to the persisted UI limit of 500). **Separate files** preserves one panel per PNG. **Combined panels** puts the real split/continuation panels into one vertical, paginated figure with one common legend and scale; each panel retains its own X-axis. The main header keeps only the voltage, optional set name, metric, and a compact split caption such as `Split: <value>`; project and scope are report-caption context. Every figure uses a fixed, named inch-based layout: header, optional split-panel header, optional X-group band, matrix, optional case-label band, and footer. X grouping shows only the selected token value above the matrix; it is not repeated in the main header or case labels. Split categories are rendered from the selected project token as `Split: <value>` and never as an equality. Long Y-axis and MM labels wrap at readable widths within the fixed tick-label band. Case labels are drawn in a dedicated band below the heatmap and omit tokens represented by Y/X/Split or constant in that panel. If no residual case identity remains, the case-label band is omitted because the row and X-group labels already identify the column; selected grouping tokens are never restored as a fallback. Equal compact labels are allowed in different visible X-groups or split panels; only a true collision within the same visible context invokes an unselected-identity fallback. Continuation order is communicated by the output filename and page order, so `part i/n` is not printed inside the figure. **Automatic** combines only a small panel set (up to the configured **Max panels per image**, default 4) and uses separate files for larger sets. No case is synthesized by stacking: every panel is derived from the same filtered case columns as separate mode. Each set/voltage render stages its images and transactionally rolls back the prior voltage images if replacement fails; disabled/renamed set folders and removed voltage outputs are cleaned only after the current scope render succeeds. A full analysis renders the enabled sets once and the report consumes those images; report-only mode reuses the existing images without changing them. Use **Rebuild heatmaps** to regenerate after a presentation-setting change. Event-only batch creation/rendering does not clear these outputs when Sustained SDPF was not selected.

Normal heatmap rendering reuses an unchanged per-scope/voltage render through a compact `heatmap_renders` record in the project's existing `.state/analysis_cache.json`. Its signature includes the validated Sustained result/source fingerprint, observations and governing result, scope, voltage, normalized enabled heatmap sets, Sustained settings, and grouping metadata. The output manifest records only relative paths, sizes, and modification times; each PNG is checked for a valid PNG signature before it is reused. A changed signature or missing/invalid/modified output triggers a full render for that voltage. The cache has render-record version 1 and stores no image or waveform data. This keeps heatmap timestamps stable so report signatures remain valid on unchanged warm runs. **Rebuild heatmaps** passes a force flag and always redraws the images; the normal analysis path may reuse them.


Combined heatmap panels repeat every Y-group value on each panel, including Fault type, MM element, and case-token rows, so each panel remains independently readable. No separate vertical Y-dimension caption is added: the named view in the horizontal title and the row labels provide the grouping context consistently for every view.

## 7. Event plots and reports

The event selection method uses envelope workbook rows to choose representative Case/Run/MM points:

| Event | Source sheet | Trace |
|---|---|---|
| `TOV` | `LLp` | Both |
| `SFO` | `LLp` | Both |
| `SA` | `LGp` | LGp |

The selected row is the nearest time to the configured event time. Exact matches are preferred; a nearest match is accepted within `0.001 s`. If no valid row is within that tolerance, no plot job is created for that event/case. Defaults are SFO `0.004 s`, TOV `0.020 s`, and SA `0.100 s`.

Those Case/Run/MM selections are written to plot batch workbooks. The embedded MM plotting engine then reads the raw waveform data for the requested plot/export. Resonance plot batches are built from the already-selected Top N rows in the result tabs of `Resonance_Checks.xlsx`, not by re-running the checks. App-generated event, resonance, and Sustained SDPF plot rows request the standard limits and violet TOV-window markers (`tov_window_count = 4`). They do not add a Sustained-specific plot start or end time; the normal available waveform range is used unless a manually edited batch row explicitly supplies one.

During rendering, the app first expands every valid selected scope/event batch into concrete MM jobs for the project. Three or more jobs with at least two cache-local Case/Run groups share one bounded Windows process pool, capped at four workers; related jobs are submitted in chunks of up to eight so each child can reuse its process-local waveform data. A single group or smaller batch remains sequential because process startup is more expensive than the work. Each worker creates its own embedded renderer and waveform Excel exporter, reads only the time plus requested waveform columns, and uses a write-only workbook for raw waveform exports. A pool-start or child-worker failure retries the same plans sequentially. The parent process retains the per-event staging and atomic replacement contract: a generated event/check directory is replaced only after all of its jobs succeed, while a failed or cancelled uncommitted stage is removed. Successful folders contain only PNG/Excel outputs; the project's single `.state/analysis_cache.json` stores the normalized job/source signature and compact output metadata. A later render skips the event when that entry and the output file set still match; any changed source, batch row, export setting, or manifest version causes a normal rerender. The pool is project-scoped because each project has a different run index; envelope building, batch creation, heatmaps, and report assembly remain separate dependent stages.

Sustained SDPF heatmap pages use the same three-job threshold, Windows `spawn`
process policy, four-worker cap, bounded queue, prompt cancellation, and
sequential fallback. The parent builds the compact heatmap layout once per
configured set and voltage, workers render only independent staged PNG pages,
and the parent atomically replaces the complete voltage/set output after all
pages succeed. This changes rendering concurrency only; it does not change
grouping, split, incidence, or selection logic.

Envelope builds do not retain raw waveform arrays between runs. When the project-specific **Cache analyzed run data** setting is enabled, the separate `.state/envelope_data.sqlite3` cache retains derived per-run envelope arrays and Sustained result rows, validated by source metadata and calculation settings; it never stores raw PSCAD `.out` samples. Cache format version 2 stores both time and `Max_*` arrays as `float64`, preserving the source precision used by envelope reduction and resonance checks. The cache format version invalidates prior run rows, and envelope calculation version 2 invalidates prior complete-stage manifests, forcing one correctness rebuild after this update. Those rows are then replaced under the same run/voltage key; subsequent unchanged runs can use the normal complete-stage skip. A production cold/warm comparison on the available 150-run example reused all 450 run-voltage entries and produced identical semantic contents in all three voltage-envelope workbooks. A controlled cache-format comparison measured a 52% whole-cache increase on that reference dataset (10.69 MB to 16.25 MB); exact size depends on run lengths and signal density. Cache writes are committed once per build. When disabled, a required envelope build bypasses that cache. The project `.state/analysis_cache.json` still keeps one small envelope signature and generated-output record so an unchanged complete stage can be skipped.

The project analysis cache has one explicit schema version and stores stage signatures, output paths, sizes, modification times, and the project cache setting. Its envelope signature includes both the current Sustained result version and the summary-workbook format version, so a summary-only layout change rebuilds the envelope/summary outputs while leaving the engineering result schema unchanged. Sustained plot jobs apply the same project SDPF RMS overrides used by detection and retain the workbook SIWL fields unchanged; the plot signature includes the resulting effective limits and current Sustained result version.

The Sustained result version is also included in the centralized plot and report signatures. A plot or DOCX produced from an obsolete Sustained result cannot be accepted by a later report-only/render-only action; the affected output is regenerated from the current result JSON.

Reports reuse the generated dashboard, envelope, waveform, and resonance plot outputs. Envelope summary values use the same nearest-time helper as plot batch selection, so reports and event batches do not implement separate time-selection rules. Report generation records its source/output signature in the project's `.state/analysis_cache.json`; a voltage DOCX is skipped only when the selected source figure/workbook metadata, report settings, and existing output metadata still match.

Dashboard figure metadata is cached per canonical project path. The UI combines the cached catalogs into one union by default; `All checked` applies one compact checked-ID list to every checked project, while clearing it exposes and persists the current project's selection. When shared mode is enabled again, the active project's selection becomes the shared source and existing local selections are preserved. The report builder still receives a separate dashboard-ID list for each project, so a figure absent from a project is skipped and a figure selected for one project is not inserted into another project's report. Existing project-specific or former global selections are migrated into the shared selection once and saved in the current format.

## 8. Settings that change the method

The following values are persisted in the session and passed into the build/check functions:

| Setting | Default/current behavior |
|---|---|
| Envelope time step | `0.002 s` |
| Envelope time end | Project `Final duration` automatically; manual positive cap when automatic mode is cleared; `1.0 s` fallback if timing is unavailable |
| Envelope workers | Automatic ceiling of 80% of logical CPUs, capped at `60`; manual override available |
| Envelope dashboard inputs | Project-specific checkbox, off by default; writes per-scope `LGp.csv`, `LLp.csv`, and, when ranked metrics exist on the fixed 0.002 s grid, `RunEnvelopePeaks.csv.gz` during envelope build; preserves existing files when off |
| Frequency fallback | Waveform zero-crossing detection first; then project `Input_Data!B16` by default or the per-project manual fallback; shared `50 Hz` only if the selected project fallback is unavailable |
| High Voltage factor | `5.0 × Um × sqrt(2)` |
| NonConv `CB_IIp` / `CB_IIr` | `400` / `200` |
| Resonance Top N | `1` per check/voltage/type |
| Resonance multiplier | `sqrt(3)` |
| Release mode | Automatic by default |
| Rolling p95 window / minimum samples | `0.020 s` / `10` |
| Growth window fraction | `0.20` |
| Minimum positive fraction | `0.60` |
| Minimum growth ratio | `1.05` |
| Minimum level over `Vlim` | `0.50` |
| Minimum growth delta | `0.01 × Vlim` |
| Sustained SDPF minimum persistence | `20 ms` peak-envelope duration |
| Sustained SDPF derived cycle coverage | `ceil(duration × project frequency)` minimum consecutive complete cycles, also reported with the result |
| Sustained SDPF safety threshold | `SDPF / 1.15` (fixed) |
| Move envelope labels | Enabled by default; two post-render passes with fixed 5-point clearance: first LL label at the highest valid Y, LL labels above LL, LG labels between LL/LG or below LG when the gap cannot contain the full label, then vertical-only connector-line repairs at the existing X position; a first-pass-safe first LL label is skipped in the repair pass, and horizontal movement remains a first-pass last resort |

Changing envelope-build duration or High Voltage settings requires running the envelope build again to regenerate the affected workbook data. Changing chart-axis settings only requires rebuilding charts. Changing resonance thresholds requires rebuilding the checks; rebuilding only the charts does not recalculate findings.

## 9. Important interpretation limits

- The High Voltage threshold and the resonance `Vlim` are different calculations and use different configured quantities.
- The base envelope workbook is a ranked representative envelope. The resonance checks use chronological per-run envelopes retained during the same build.
- TOV/SFO/SA event rows are nearest-time selections from the representative workbook; they are independent from the resonance findings and Sustained SDPF candidate selection.
- A short run is not extended with zeros. Missing tail samples are ignored during merge.
- A High Voltage finding for one phase excludes the whole Case/Run/bus from both LGp and LLp, unless the exact UI include override is active.
- Sustained SDPF is an insulation-stress duration check only; it is not an IEC/TOV frequency-content classifier.
- Sustained SDPF summary rows include all Case/Run/MM observations for audit and manual selection. The ranked workbook includes both the threshold-specific qualification duration and the separate full-wave continuous duration used for ranking; its Excel headers use readable ASCII labels such as `kVpeak`. Only a voltage with at least one qualifying fixed path produces a governing Sustained plot; a valid cache without a selected representative can still produce a DOCX incidence-heatmap section.
- The Sustained SDPF JSON is versioned compact metadata, not a replacement for the representative envelope workbook or a persisted waveform cache. It stores the merged heatmap flags and governing report result; source freshness is represented by one fingerprint and compact source-directory roots shared by all voltage levels. The two-sheet summary workbook is regenerated during the envelope/check build from the same in-memory observations and does not trigger another raw waveform read; it is an audit/selection workbook, not a plot manifest.
- Excel COM is required for workbook AutoFit, chart creation, dashboard refresh, and some report figure workflows.
- The methods describe the current implementation; changes to source modules or settings should be reflected here and in `docs/CURRENT_CONTEXT.md`.
