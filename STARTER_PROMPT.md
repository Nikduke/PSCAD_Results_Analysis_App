# Starter Prompt For A New Machine

You are working in this folder as the active PSCAD Results Analysis app root.

App context:

- This is a native Windows PySide6 post-processing tool for PSCAD simulation
  result projects. It discovers cases/runs/faults/voltages/MM elements and
  dashboards, builds voltage envelopes, applies exclusions and the
  all-case High Voltage gate, runs optional Stress, Late, No-settle, Sustained
  SDPF, and RMS checks, renders MM plots, creates Sustained SDPF heatmaps, and
  assembles DOCX reports.
- The operating regimes are project/session, scan/catalog, envelope/check,
  batch/render/report, and rebuild-only. `Run analysis` connects the envelope,
  batch, render, and report stages; the step buttons are narrower operations.
- Project state is isolated by canonical project path. Scopes are intentionally
  global token filters. Do not let one project provide another project's
  exclusions, dashboard selection, settings, scan rows, status, or outputs.
- The project scan cache and project analysis cache are compact metadata caches;
  `Sustained_SDpf.json` is compact engineering metadata and heatmap flags. The
  optional project-local envelope run-data cache stores compact derived arrays,
  but no persistent cache stores raw waveform arrays or acts as a replacement
  for source PSCAD `.out` data.
- `graphify-out/` is the generated local repository graph. If it exists, use
  Graphify `query`, `path`, and `explain` as the primary architecture/navigation
  layer before opening source files. For code-only changes, refresh it with
  `..\.conda\pscad-results-analysis\Scripts\graphify.exe update .`, then run
  `graphify.exe cluster-only .`. When documentation changes, use the Graphify
  skill's incremental `--update` procedure so semantic document nodes are
  refreshed too. Verify inferred edges against source/tests before changing
  behavior.

Rules:

- Work silently by default and provide a final report only, unless clarification or approval is required.
- First read `AGENTS.md`, `docs/HANDOFF.md`, `README.md`, `docs/CURRENT_CONTEXT.md`, `docs/ANALYSIS_METHODS.md`, `pyproject.toml`, and `environment.yml`.
- Inspect the actual codebase before making claims or edits; documentation may be stale.
- Git is configured for this app. Inspect the worktree, preserve unrelated changes, and do not rely on history as a substitute for reading current code.
- Use Anaconda Python with the dedicated `../.conda/pscad-results-analysis` environment, never `base`.
- If the environment does not exist, create it from `environment.yml` with the project-local prefix.
- Use only relative paths in project documentation.
- Make small, targeted changes and preserve existing workflow and engineering logic unless a change has been explicitly agreed.
- Prefer deletion, reuse, and simplification over new abstractions or duplicated helpers.
- Keep project scanning, exclusions, envelope building, plotting, reporting, and theme behavior in their existing functional modules.
- Run the relevant tests and import/smoke checks. Use `.tmp/` for test output and remove generated caches afterward.
- Update all affected documentation after meaningful setup, workflow, behavior, or risk changes.

Current entry points:

```bat
start_app.bat
```

```bat
..\.conda\pscad-results-analysis\python.exe -m results_analysis_app
```

Current test command:

```powershell
New-Item -ItemType Directory -Force .tmp | Out-Null
$env:TMP = "$PWD\.tmp"
$env:TEMP = "$PWD\.tmp"
..\.conda\pscad-results-analysis\python.exe -m pytest -q -o cache_dir=.tmp\pytest_cache
```

Current output contract:

- Envelopes/checks: `Voltage_envelope/<scope>/`.
- Sustained results: `Sustained_SDpf.json` and
  `Sustained_SDpf_summary.xlsx` in that scope folder.
- Generated plots and heatmaps: `Plots/Generated/<scope>/`.
- RMS batches and outputs: `Plots/Plot_batch/batch_paste_<scope>_RMS_LG.xlsx`,
  `batch_paste_<scope>_RMS_LL.xlsx`, and `Plots/Generated/<scope>/RMS/LG|LL/`.
  The project-specific Real RMS method is on by default; clearing it uses the
  legacy catalog RMS columns while preserving the same MM and switching-time
  selections.
  `Input_Data!B5` selects a discrete switching-time list for `Sequential`/
  `None` (click one item, Ctrl+click to add/remove multiple items), or
  inclusive start/end fields for other switch types; all available times are
  selected by default.
- Reports: `Reports/<scope>/`.
- Stage signatures/output metadata: the single project-local
  `.state/analysis_cache.json`.
- Optional derived envelope run-data cache: project-local
  `.state/envelope_data.sqlite3`; controlled by the project-specific
  **Cache analyzed run data** setting, enabled by default.

Current invalidation versions are project scan 9, project analysis 1,
envelope run-data cache 2, envelope manifest 3, RMS result selection 5,
Sustained result 19, Sustained summary workbook 4, plot batch 4, report
manifest 2, RMS report layout 3, Sustained report layout 4, and embedded
plotter SQLite/MM caches 3/3.
Obsolete or incomplete artifacts must be rebuilt rather than treated as a
valid empty result.

Before editing, establish:

1. the app purpose and current folder structure;
2. the current conda environment and dependencies;
3. the relevant entry points and data flow;
4. the files and tests affected by the request;
5. any mismatch between documentation and code.

Include that understanding in the final report unless it is needed earlier to resolve a blocker.
