# PSCAD Project and Results Layout Guide

**Purpose:** describe the ordinary and PNI directory layouts observed in the
four supplied examples, then give a data model that a new results application
can use without depending on one project's member names or run counts.

This guide separates facts documented by PSCAD Help from conventions observed
in the supplied project folders and in this app. `Case_folder`, `.if15_x86`,
`.if18`, and `Statistic*.out` are used as file-system conventions in these
examples; they are not presented as universal PSCAD folder or statistic-file
rules.

Inspected example roots:

- `C:\Users\AndreyNikishin\MY_Code\Project_structure_example`
- `C:\Users\AndreyNikishin\MY_Code\Case_example`
- `C:\Users\AndreyNikishin\MY_Code\PSCAD_Results_Analysis_App\Original_examples\07_PNI_example_case`
- `C:\Users\AndreyNikishin\MY_Code\PSCAD_Results_Analysis_App\Original_examples\08_PNI_example_case_2`

## 1. Keep the meanings of “project” and “case” separate

| Term | Meaning in PSCAD or these result folders |
| --- | --- |
| Workspace (`*.pswx`) | A saved PSCAD workspace can hold multiple projects. The workspace is the container/session for the loaded project set. |
| Case project (`*.pscx`) | A PSCAD model that can be compiled and run. In PNI, each subsystem is represented by its own case project. |
| Logical case | A post-processing grouping used by the folder layout. In the ordinary example it corresponds to one project/output directory; in PNI it is the directory containing all subsystem projects for one complete simulation scenario. |
| Run | One run of a project, identified in these text-output examples by the numeric `_rNNNNN` suffix. |
| PNI member | One subsystem project and its own generated output directory inside a logical PNI case. |
| Compiler-output directory | A directory such as `Project.if15_x86` or `Project.if18` containing run `.inf` and `.out` files. The suffix varies between supplied examples. |

“Case” is overloaded. A PSCAD **case project** is one model file. A **logical
case** in an analysis app is a grouping key for results. In an ordinary result
layout those often line up one-to-one. In a PNI result layout, one logical case
contains several PSCAD case projects, one for each subsystem.

## 2. What `Case_folder` means here

`Case_folder` is a storage convention used by the supplied project trees and
the current analysis app. PSCAD Help describes projects, workspaces, and
output formats, but does not define a special `Case_folder` directory. Its
legacy output help describes output files under a project temporary folder;
the supplied trees organize or stage those outputs under `Case_folder`.

In the ordinary multi-case example, `Case_folder` directly contains each
case's `.pscx` file and its compiler-output directory. In the PNI examples,
`Case_folder` contains one directory per logical case, and each logical case
directory contains multiple subsystem projects and output directories.

The `Case_example` is a useful variation: it has no `Case_folder` and no
`.pscx` or `.pswx` in the supplied root. Its run output is directly under one
`*.if18` compiler-output directory, beside a `Plots` directory. A general
consumer should therefore either support an explicit output-folder input or
state that it requires the `Case_folder` packaging convention.

## 3. Ordinary (non-PNI) layout

The `Project_structure_example` shows a project root with three ordinary
cases. Each case has one project file and one compiler-output directory:

```text
Project_root/
├── Hai_Long_HL2A.pswx
├── Hai_Long_HL2A.pscx
├── Input_Data_PSCAD_Python_v11.xlsx
├── Case_folder/
│   ├── C71_S1_V1_A2.pscx
│   ├── C71_S1_V1_A2.if15_x86/
│   │   ├── C71_S1_V1_A2_r00001.inf
│   │   ├── C71_S1_V1_A2_r00001_01.out
│   │   ├── C71_S1_V1_A2_r00001_02.out
│   │   ├── ...
│   │   ├── C71_S1_V1_A2_r00020.inf
│   │   └── Statistic_01.out
│   ├── C71_S1_V2_A2.pscx
│   ├── C71_S1_V2_A2.if15_x86/
│   ├── C71_S1_V3_A2.pscx
│   └── C71_S1_V3_A2.if15_x86/
├── Results/
├── Dashboards/
├── Plots/
└── Reports/
```

Each of the three output directories has 20 run `.inf` files and one
`Statistic*.out` file. The logical case can be derived from the project/output
stem, and the run from the `.inf` filename. A different supplied folder,
`Case_example`, has 50 runs in one `.if18` output directory, showing that the
compiler-output folder suffix and run count vary.

## 4. PNI layout

PSCAD Help describes PNI as multiple case projects representing parts of one
complete electrical network. Each subsystem runs as a separate EMTDC process;
the projects are linked through PNI and run together in a workspace. The
directory structure below is how the supplied projects package the resulting
files, not a layout mandated by PSCAD Help.

```text
Project_root/
├── HKW_WS.pswx
├── HKW.pscx
├── STR_A.pscx
├── STR_B.pscx
├── ...
├── STR_L.pscx
└── Case_folder/
    ├── C1_F01/                         <- one logical simulation case
    │   ├── HKW.pscx                    <- subsystem case project
    │   ├── STR_A.pscx                  <- another subsystem case project
    │   ├── ...
    │   ├── HKW.if15_x86/               <- HKW's run outputs
    │   │   ├── HKW_r00001.inf
    │   │   ├── HKW_r00001_01.out
    │   │   ├── ...
    │   │   └── Statistic_01_01.out
    │   ├── STR_A.if15_x86/             <- STR_A's run outputs
    │   │   ├── STR_A_r00001.inf
    │   │   ├── STR_A_r00001_01.out
    │   │   └── ...
    │   ├── STR_B.if15_x86/
    │   └── ...
    └── ...
```

Both supplied PNI roots also contain same-named `*.pscx` files at the project
root and inside the logical-case directories. This guide does not assume those
files are identical or decide which copy a future editor should modify; resolve
workspace references and project intent before editing model files.

The key identity is **(logical case, run)**. For example, run 1 of `C1_F01`
consists of the run-1 output from every subsystem member. Those files are
parts of one simulation, not independent logical cases, and their waveforms
must not be concatenated as if they were one signal stream.

The requested measurement group determines the waveform owner. For example,
in `07_PNI_example_case`, `MM_66_WTT31` is described in STR_A's run `.inf`, so
the waveform reader must use STR_A's `.inf` and its associated `.out` files.
Fault/event statistics are separate run metadata: the sample's statistic
file is under HKW. The statistics owner can differ from the waveform owner.

Do not use the example's member names or count as rules. The app should find
member output directories from the run files it actually discovers. Support
directories such as `Vestas` and `Plots` can also appear inside a logical case;
their presence does not make them subsystem members.

## 5. What the supplied examples demonstrate

| Example | Observed logical cases and members | Runs | Statistic-file observation |
| --- | --- | --- | --- |
| `Project_structure_example` | Three ordinary project/output pairs directly under `Case_folder` | 20 per case | One statistic file in each output directory; headers include `Run #`, switching-time fields, `Fault_type`, and `Fault_time`. |
| `Case_example` | One output-only `O2_P0_S1_66D01.if18` directory; no `Case_folder` in the supplied root | 50 | `Statistic_0001.out` is beside the run output; its header contains `FLT_type` and `Fault_type` fields. |
| `07_PNI_example_case` | One logical case, `C1_F01`, with 13 subsystem projects and 13 output directories | 50 per member (650 member `.inf` files) | One file under HKW; header includes `Fault_type` and `Fault_time`. Run 1 code `1` corresponds to `AG` in the supplied MM-results CSV. |
| `08_PNI_example_case_2` | Two logical cases, `C1_LR01` and `C1_LR02`, each with 13 subsystem projects and output directories | 10 per member in each case | One file under HKW per logical case; the header contains only `Run#` and `Tswitch`, with no `Fault_type` field. |

These observations matter when designing a reader:

- The run count can differ between projects and PNI cases.
- PNI member counts and names must be discovered, not fixed at 13 or HKW/STR.
- Statistic files can be absent from the waveform-owning member.
- Statistic tables can have different header names and omit fields such as
  `Fault_type`. Missing values must remain missing unless another source
  supplies them; do not manufacture a fault label.
- A single-stat-file PNI example does not prove that every PNI case has one
  statistic file. A reader should search the whole logical case and define a
  stable policy for duplicate rows and conflicting values.
- The current app keeps event fields from the first row in sorted file order,
  fills a missing fault value from the first later nonmissing value, and uses
  the first nonmissing value when labels conflict. It does not currently warn
  about those conflicts; a new app can make them visible.
- Group only run files that actually exist. If a workflow requires every
  subsystem to provide a matching run, report incomplete member sets rather
  than synthesizing a missing member waveform.

## 6. File roles and relationships

| File or folder | Role for a results application |
| --- | --- |
| `*.pswx` | Workspace file used by PSCAD to load a project set. It is not a waveform file. |
| `*.pscx` | Case-project model file. In PNI, there is one project per subsystem member. |
| `*.pslx` | PSCAD library project; often a dependency rather than a case result. |
| `*.psmx`, `*.bakx` | Auxiliary/meta or backup files seen beside project files; do not treat them as run outputs. |
| `*.if15_x86`, `*.if18` | Example compiler-output directory names. Inventory their contents instead of parsing the suffix as a logical case or run. |
| Per-run `*_rNNNNN.inf` | Text information/descriptor file for one run. In these examples it supplies channel number (`PGB`), description (`Desc`), group (`Group`), and units. |
| Per-run `*_rNNNNN_01.out`, `..._02.out`, etc. | Text waveform data files for that `.inf` run. The first data column is simulation time; the other columns hold output-channel values. |
| `Statistic*.out` | Headered run-summary table in these examples. It may contain switching/event time and fault fields, but the schema and location vary. Its `.out` extension does not make it a waveform file. |
| `Results/*.csv` | Project result/catalog tables, such as the supplied MM or CB result lists. These are distinct from raw run waveform output. |
| `Dashboards/`, `Plots/`, `Reports/`, `Voltage_envelope/`, `.state/` | Presentation, analysis, cache, or generated-output areas in the project packaging. They are not PNI subsystem members. |

For legacy text output, the `.inf` descriptor links a channel number to a
numbered `.out` file and channel column. This app uses the PSCAD legacy
10-channel grouping: for one-based `PGB = n`, output-file number is
`((n - 1) // 10) + 1`, and channel offset within that file is
`((n - 1) % 10) + 1` (the physical `.out` column is one more because column 1
is time). Use the `.inf` from the same run and member as the waveform `.out`;
never choose a same-numbered `.out` from a sibling PNI subsystem.

PSCAD Help's legacy naming convention can also include namespace, rank,
multiple-run, and output-file-number fields:
`<namespace>_r##_m#####_##(#).out`. The supplied examples use simpler stems
such as `_r00001_01.out`; a new reader should parse the naming variants it
supports instead of requiring that one exact example pattern.

## 7. Recommended data model for another application

Keep source identity separate from display labels and filenames:

```text
ProjectRoot
  LogicalCase
    RunNumber
      MemberProject[]                 # one in ordinary layout; several in PNI
        InfPath
        SignalDescriptors[]           # PGB, Group, Desc, Units
        WaveformFiles[]               # files resolved relative to this INF
      StatisticSources[]               # case-scoped; may be in another member
```

Recommended discovery and read order:

1. Start from an explicit project root or selected output folder. Detect whether
   the run files are in the ordinary `Case_folder/<output-dir>/` layout, the
   PNI `Case_folder/<logical-case>/<member-output-dir>/` layout, or a detached
   output folder like `Case_example`.
2. Discover run `.inf` files and parse the run suffix. Build ordinary runs as
   `(case, run) -> one INF`; build PNI runs as
   `(logical case, run) -> member INF paths`.
3. For a requested signal/group, inspect each member `.inf` and select the
   unique member whose descriptor matches the requested `Group`. Report no
   match or multiple matches as data errors. Read waveform columns using that
   INF's descriptor mapping.
4. Search statistic files across the whole logical case, parse columns by
   header names/aliases, and join rows by `(logical case, run)`. Do not assume
   the statistics file is beside the waveform owner or that every table has
   the same fields.
5. Preserve unknown/missing metadata. If duplicate rows conflict, apply a
   documented deterministic rule and make conflicts visible to the user or
   log. Do not convert a missing fault code into a guessed fault name.
6. Keep source folders separate from generated plots, reports, caches, and
   exports. Make output paths configurable so the tool does not write into a
   supplied PSCAD source tree unexpectedly.
7. These examples use legacy text `.inf/.out`. PSCAD Help also documents the
   binary `.psout` format (introduced with PSCAD V5 in the inspected help); a
   new reader must either support that format or clearly state that its input
   must be exported as text.

The current app's corresponding implementation is in
`src/pscad_plotter_app_v3/services/project.py` (project/output discovery and
run index), `project_conventions.py` (case/run and statistic conventions),
`waveform_io.py` (descriptor and waveform mapping), and `renderer.py` (MM
owner selection and plot metadata). These modules describe this app's
supported conventions; another app should reuse the identity model while
choosing its own supported roots, formats, and conflict policy.

## 8. What PSCAD Help documents, and what these examples add

The local PSCAD Help says that case projects use `*.pscx`, workspaces can
contain multiple projects, and PNI joins separate subsystem case projects into
one simulation in a workspace. It describes legacy text `*.inf/*.out` data,
the time column, and how `.inf` information maps output channels to data
columns. It also documents binary `*.psout` as a format introduced with PSCAD
V5.

PSCAD Help does **not** define this repository's `Case_folder` layout, the
`.if15_x86`/`.if18` directory names, the sample `Statistic*.out` schemas or
locations, or the sample fault-code meanings. Those details above come from
the four inspected project trees and the current app conventions.

Local source citations (converted from `ol-help.chm`; no PSCAD version is
stated in the inspected pages):

- `converted_chm_obsidian_vaults/ol-help/topics/PSCAD/The_Application_Environment/Terminology_and_Definitions.md` > **Projects**, **Case**, **Workspace**
- `converted_chm_obsidian_vaults/ol-help/topics/PSCAD/Parallel_and_High_Performance_Computing/Electric_Netwrok_Interface_(ENI).md` > **Parallel Network Interface (PNI)**, **Setting Up the PNI**
- `converted_chm_obsidian_vaults/ol-help/topics/PSCAD/Features_and_Operations/EMTDC_Output_Files.md` > **Text *.inf/*.out Format Files (Legacy)**, **Output File Naming Convention**, **Multiple Output Files**, **Column Identification and the Information File**, **Binary *.psout Format Files**
